"""本轮工具投影的字段级数字证据注册表。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

EvidenceDomain = Literal["ledger_fact", "knowledge_reference", "derived_scenario", "hypothesis"]

_SIMPLE_PATH_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DECIMAL_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_MONEY_RE = re.compile(r"(-?\d[\d,]*(?:\.\d+)?)\s*(亿元|万元|元)")
_ENTITY_KEYS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("store", "store_name", ("store_key", "customer_id", "customer_name")),
    ("customer", "customer_name", ("customer_id", "store_key", "canonical_key")),
    ("product", "product_name", ("canonical_sku", "sku", "product_id")),
    ("region", "region_name", ("route_name", "region_key", "region_id")),
    ("sales_rep", "rep_name", ("sales_rep_name", "rep_id", "user_id")),
    ("warehouse", "warehouse_name", ("warehouse", "warehouse_id")),
    ("brand", "brand", ("brand_keyword",)),
    ("category", "base_category", ("category",)),
    ("unit", "unit_name", ("unit_key",)),
)
_FREQUENCY_LABELS = {
    "current": "当前频次",
    "biweekly": "双周配",
    "monthly": "低潜月配",
}
_NON_NUMERIC_KEYS = frozenset(
    {
        "id",
        "code",
        "date",
        "month",
        "year",
        "period",
        "sku",
        "barcode",
        "doc_no",
        "doc_ref",
        "order_no",
        "return_no",
        "external_code",
        "store_key",
        "canonical_key",
        "entity_key",
    }
)
_COUNT_KEY_RE = re.compile(
    r"(?:_count|_rows|_visits|_terminals|_stores|_orders|_docs|_items|_days|_units)$"
)
_METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "net_sales": (
        "退货冲减后净销",
        "退货冲减后销售",
        "退货冲减后",
        "冲减退货后",
        "已核成本销售",
        "净销售额",
        "净销售",
        "净销分母",
        "销售分母",
        "净销",
        "销售额",
        "营收",
        "销售",
    ),
    "roi": ("ROI", "投资回报率"),
    "benefit": ("增量收益", "活动增量收益"),
    "investment": ("自费净投入", "活动净投入"),
    "gross_sales": (
        "毛销售额",
        "毛销售",
        "销售总额",
        "总销售额",
        "总销售",
        "开单销售额",
        "开单金额",
        "开单额",
        "含退销售额",
        "退前销售额",
        "退前销售",
        "毛销",
        "销售额",
        "销售",
    ),
    "returns": (
        "销售退货",
        "退货金额",
        "退货额",
        "销退金额",
        "销退额",
        "退货冲减",
        "冲减退货",
        "冲红退货",
        "折扣冲退",
        "折扣冲减",
        "折让冲减",
        "折扣金额",
        "折让金额",
        "商业折让",
        "退货",
        "销退",
        "冲退",
        "冲红",
        "红冲",
        "退回",
    ),
    "unattributed_returns": (
        "未归属到门店的退货",
        "未归属门店的退货",
        "未分配到门店的退货",
        "未归属门店退货",
        "无门店归属退货",
        "未归属退货金额",
        "未归属退货",
        "未归属金额",
        "无归属退货",
        "未归属",
    ),
    "unattributed_return_lines": (
        "未归属退货行",
        "未归属明细行",
        "未归属行数",
        "未归属笔数",
        "未归属",
    ),
    "return_rate": ("退货率", "销退率"),
    "true_return_rate": ("真实退货率", "真实销退率"),
    "order_count": ("订单量", "订单数", "订单", "开单量", "单数"),
    "valid_order_count": ("有效订单数", "有效订单", "确认订单", "订单量", "订单数", "订单"),
    "pending_confirmation_order_count": (
        "待确认订单数",
        "待确认订单",
        "未确认订单",
        "待确认单",
        "待确认",
    ),
    "pending_confirmation_amount": (
        "待确认订单金额",
        "未确认订单金额",
        "待确认金额",
        "未确认金额",
        "待确认订单",
        "未确认订单",
        "待确认",
    ),
    "confirmed_orders": ("确认订单", "确认订单量", "订单"),
    "confirmed_returns": ("确认退货", "确认退货单", "退货单"),
    "business_days": ("营业天数", "业务天数", "同步天数", "有效天数", "工作日", "营业日"),
    "return_doc_count": (
        "退货原单",
        "退货单据",
        "退货笔数",
        "退货单数",
        "退货张数",
        "张退货",
        "退货单",
    ),
    "active_stores": (
        "活跃门店",
        "活跃终端",
        "开单门店",
        "开单终端",
        "动销门店",
        "动销终端",
    ),
    "active_store_count": (
        "活跃门店数",
        "活跃终端数",
        "活跃门店",
        "活跃终端",
        "开单门店",
        "开单终端",
        "动销门店",
        "动销终端",
    ),
    "active_sku_count": (
        "活跃单品数",
        "活跃单品",
        "活跃商品数",
        "活跃商品",
        "动销单品",
        "动销商品",
        "开单商品",
        "活跃SKU",
        "品动销",
        "款动销",
        "单品动销",
        "商品动销",
        "动销品",
        "动销款",
        "动销",
    ),
    "fee_sales_ratio": ("费销比", "费用销售比", "费用率"),
    "fee_rate": (
        "费用率",
        "费销比",
        "费用销售比",
        "费用占比",
        "费用占净销",
        "占净销",
        "期间费用",
        "总费用",
        "费用",
    ),
    "distribution_rate": (
        "铺货率",
        "终端覆盖率",
        "动销覆盖率",
        "门店覆盖率",
        "终端动销率",
        "门店动销率",
        "开单覆盖率",
        "覆盖比例",
        "覆盖率",
    ),
    "terminal_base_count": (
        "终端基数",
        "建档终端",
        "在册终端",
        "建档门店",
        "在册门店",
        "总终端",
        "总门店",
        "门店基数",
        "终端总数",
        "全部终端",
        "家终端中",
        "终端门店",
        "铺货率",
        "终端共",
        "终端里",
    ),
    "total_terminals": (
        "终端基数",
        "总终端",
        "建档终端",
        "在册终端",
        "终端总数",
        "全部终端",
        "终端共",
        "终端里",
    ),
    "ordered_terminal_count": (
        "下单终端",
        "开单终端",
        "活跃终端数",
        "活跃终端",
        "订货终端",
        "进货终端",
        "覆盖终端",
        "覆盖门店",
        "铺货终端",
        "铺货门店",
        "动销终端",
        "铺货覆盖",
        "铺货率",
        "终端覆盖率",
        "动销覆盖率",
        "覆盖了",
        "已覆盖",
        "有订单",
        "有下单",
        "有进货",
        "已下单",
        "覆盖",
        "铺货",
        "下单",
        "订货",
        "进货",
    ),
    "silent_or_churn_count": (
        "沉默/流失预警终端",
        "沉默/流失预警",
        "沉默或流失预警",
        "沉默及流失预警",
        "沉默与流失预警",
        "沉默流失预警",
        "沉默/流失",
        "流失预警终端",
        "流失预警",
    ),
    "ambiguous_sales_line_count": (
        "待核同单同品无行号记录",
        "同单同品无行号",
        "无行号记录",
    ),
    "silent": ("沉默终端", "沉默门店", "沉睡终端", "沉睡门店", "沉默预警", "沉默"),
    "never_ordered": ("从未下单", "未开单终端", "零下单终端", "未下单"),
    "new": (
        "新下单终端",
        "新订货终端",
        "新开单终端",
        "新进货终端",
        "首单终端",
        "新开终端",
        "新增终端",
        "新开门店",
        "新增门店",
        "新终端",
        "新门店",
        "新客户",
        "新开",
        "新增",
        "新户",
    ),
    "active": ("活跃终端", "活跃门店", "活跃"),
    "churn_risk": (
        "流失风险终端",
        "流失风险门店",
        "濒临流失",
        "疑似流失",
        "掉单风险",
        "流失预警",
        "流失风险",
        "流失终端",
        "流失门店",
        "流失",
    ),
    "stockout_risk": ("库存缺货风险", "缺货风险", "缺货预警", "缺货"),
    "overstock_risk": ("库存积压风险", "积压风险", "积压预警", "滞销积压", "积压"),
    "near_expiry": ("临期库存", "临期预警", "临期"),
    "expired_dead_stock": ("过期死库", "过期库存", "死库", "过期"),
    "expired_dead_stock_lots": ("过期死库批次", "死库批次"),
    "healthy": (
        "健康库存",
        "库存健康品项",
        "健康品项",
        "正常库存",
        "正常周转",
        "库存正常",
        "健康",
        "正常",
    ),
    "no_sales": ("无销售记录", "无动销", "无销售", "无销量", "零动销", "未动销", "滞销无动销"),
    "days_in_week": ("周天数", "统计天数", "覆盖天数", "天数", "天"),
    "daily_avg_net_sales": ("日均净销售", "日均净销", "日均销售额", "日均销售", "日均"),
    "store_count": ("开单门店", "活跃门店", "动销门店", "门店数", "门店"),
    "sku_count": ("动销单品", "活跃单品", "开单商品", "单品数", "商品数"),
    "qoq_daily_avg": ("日均环比", "周环比", "环比变动", "环比"),
    "period_net_sales": (
        "期间净销售额",
        "本期净销售额",
        "净销售额",
        "净销售",
        "净销",
        "销售额",
        "销售",
    ),
    "values": (
        "周销售额",
        "各周净销",
        "分周净销",
        "周净销",
        "净销售额",
        "净销售",
        "净销",
        "销售额",
        "销售",
    ),
    "total": (
        "合计净销",
        "期间合计",
        "累计净销",
        "合计",
        "总计",
        "净销售额",
        "净销售",
        "净销",
        "销售额",
        "销售",
    ),
    "consecutive_drop_weeks": (
        "连续下滑周数",
        "连跌周数",
        "连续下降周",
        "连续下滑",
        "连续下跌",
        "连续下降",
        "周下滑",
        "周下降",
        "周下跌",
        "周连跌",
        "连跌",
    ),
    "row_count": (
        "明细行数",
        "订单行数",
        "应收客户",
        "应付供应商",
        "行数",
        "笔数",
        "家客户",
        "家供应商",
        "客户",
        "供应商",
    ),
    "total_count": ("今日待办", "待办总数", "要办总数", "共有", "待办", "要办", "总数"),
    "overflow_count": ("已折叠", "折叠", "其余"),
    "effective_push_cap": ("展示上限", "推送上限", "上限", "按上限", "仅展示"),
    "reorder_overdue_count": ("复购超期未订", "复购超期", "超期未订"),
    "insufficient_sample_count": ("样本不足降级", "样本不足"),
    "warning_threshold": ("应收预警线", "预警线"),
    "arrears_store_count": ("有欠款", "欠款门店"),
    "quarantine_pending_rows": (
        "待归属挂起区",
        "隔离待核行",
        "待隔离行",
        "待解挂",
        "挂起区",
    ),
    "quarantine_pending_amount": (
        "待归属挂起金额",
        "隔离待核金额",
        "待归属挂起区",
        "待解挂",
        "挂起区",
    ),
    "unbound_dimension_rows": ("未绑定维度行",),
    "covered_return_rows": ("已核退货行", "退货覆盖行"),
    "unreversed_return_rows": (
        "未冲回退货行",
        "无原单退货行",
        "未冲回退货",
        "无原单退货",
        "退货未冲回",
        "退货冲回",
        "未冲回",
    ),
    "unreversed_return": (
        "未冲回退货金额",
        "无原单退货金额",
        "未冲回退货",
        "无原单退货",
        "退货未冲回",
        "退货冲回",
        "未冲回",
    ),
    "gp1_rounding_diff": ("毛利尾差", "尾差"),
    "pending_available": ("待入库可用", "可用待核"),
    "top_return_stores_total_count": (
        "家门店发生退货",
        "家门店有退货",
        "家门店产生退货",
        "有退货门店",
        "退货门店数",
        "全集门店数",
        "退货门店共",
        "有退货的门店",
        "产生退货的门店",
        "发生退货的门店",
        "门店发生退货",
        "门店有退货",
        "门店产生退货",
        "门店存在退货",
        "涉及退货门店",
        "退货门店",
    ),
    "customer_count": (
        "欠款客户数",
        "应收客户数",
        "客户总数",
        "客户数量",
        "欠款客户",
        "应收客户",
        "客户数",
        "家客户",
        "户客户",
    ),
    "coverage": ("成本覆盖率", "覆盖率", "成本覆盖"),
    "covered_cost_rows": (
        "已核成本行",
        "成本已核行",
        "覆盖成本行",
        "成本覆盖行",
        "成本覆盖",
        "已核成本",
        "覆盖",
    ),
    "total_cost_rows": (
        "总成本行",
        "销售总行",
        "成本总行",
        "明细总行",
        "成本覆盖",
        "总行",
        "覆盖",
    ),
    "missing_cost_rows": (
        "缺进货成本",
        "缺采购成本",
        "无进货成本",
        "未录成本",
        "成本未录",
        "没有成本",
        "成本待补",
        "缺成本行",
        "未核成本行",
        "成本缺失行",
        "成本未覆盖",
        "未覆盖成本",
        "未全覆盖",
        "未完全覆盖",
        "成本不全",
        "成本未全",
        "未覆盖行",
        "覆盖缺失",
        "部分成本覆盖",
        "成本部分覆盖",
        "部分成本待核",
        "部分覆盖",
        "未维护成本",
        "无有效成本",
        "缺进价",
        "进价缺失",
        "未计入毛利",
        "未纳入毛利",
        "无法核算毛利",
        "毛利待核",
        "成本待核",
        "缺成本",
        "未覆盖",
        "缺失",
    ),
    "missing_sale_cost_rows": ("销售缺成本行", "缺销售成本行"),
    "missing_cost_skus_count": ("缺成本单品", "缺成本SKU", "缺成本商品", "无成本单品", "缺成本"),
    "baseline_missing_cost_line_count": (
        "基期缺有效成本行",
        "基期缺有效成本",
        "基期缺成本行",
        "上月缺成本行",
        "缺有效成本行",
        "缺有效成本",
        "缺少有效成本",
        "缺成本行",
        "基期",
    ),
    "current_missing_cost_line_count": (
        "本期缺有效成本行",
        "本期缺有效成本",
        "本期缺成本行",
        "本月缺成本行",
        "缺有效成本行",
        "缺有效成本",
        "缺少有效成本",
        "缺成本行",
        "本期",
    ),
    "baseline_missing_cost_ratio": ("基期缺成本占比", "排除额占比", "缺成本占比", "占比"),
    "current_missing_cost_ratio": ("本期缺成本占比", "排除额占比", "缺成本占比", "占比"),
    "valid_cost_bucket_count": ("有效成本桶", "成本桶"),
    "cost_verified_entities": (
        "已核成本主体",
        "盈亏已核主体",
        "成本已核主体",
        "成本已核商品",
        "成本已核单品",
        "成本已核门店",
        "已核成本商品",
        "已核成本单品",
        "已核成本门店",
        "成本覆盖门店",
        "成本覆盖商品",
        "成本覆盖单品",
        "有成本覆盖",
        "已核成本",
        "成本覆盖",
    ),
    "missing_cost_revenue": (
        "缺成本销售额",
        "无成本销售额",
        "缺成本收入",
        "无成本收入",
        "缺成本开单",
        "缺成本金额",
        "未计入毛利",
        "涉及销售额",
        "涉及销售",
        "涉及金额",
        "对应销售额",
        "对应金额",
        "对应收入",
        "剔除金额",
        "剔除收入",
        "单列剔除",
        "涉及收入",
    ),
    "missing_cost_line_count": (
        "缺有效成本行",
        "缺有效成本",
        "缺少有效成本",
        "有效成本缺失",
        "有效成本行",
        "缺成本明细行",
        "缺成本行",
        "无成本行",
        "未核成本行",
        "缺成本",
        "成本行",
    ),
    "excluded_sales": ("排除销售额", "剔除销售额", "未纳入销售额", "剔除收入"),
    "baseline_excluded_sales": (
        "基期排除销售额",
        "基期剔除销售额",
        "上期剔除销售额",
        "排除销售额",
        "剔除销售额",
    ),
    "current_excluded_sales": (
        "本期排除销售额",
        "本期剔除销售额",
        "当期剔除销售额",
        "排除销售额",
        "剔除销售额",
    ),
    "baseline_sales": ("基期销售额", "上期销售额", "上月销售额", "销售额", "毛销", "销售"),
    "current_sales": ("本期销售额", "当期销售额", "本月销售额", "销售额", "毛销", "销售"),
    "baseline_gross_margin": (
        "基期毛利",
        "上期毛利",
        "上月毛利",
        "已核毛利一",
        "毛利一",
        "毛利瀑布",
        "已核毛利",
        "毛利额",
        "毛利",
    ),
    "current_gross_margin": (
        "本期毛利",
        "当期毛利",
        "本月毛利",
        "已核毛利一",
        "毛利一",
        "毛利瀑布",
        "已核毛利",
        "毛利额",
        "毛利",
    ),
    "delta_gross_margin": (
        "毛利变动",
        "毛利变化",
        "毛利差额",
        "毛利增减",
        "毛利瀑布",
        "差额",
        "差值",
        "变动",
        "变化",
        "下滑",
        "下降",
        "减少",
        "增长",
    ),
    "baseline_margin_rate": ("基期毛利率", "上期毛利率", "上月毛利率", "毛利率"),
    "current_margin_rate": ("本期毛利率", "当期毛利率", "本月毛利率", "毛利率"),
    "scale_effect": ("规模效应", "销量效应"),
    "mix_effect": ("结构效应",),
    "margin_rate_effect": ("毛利率效应", "价差效应"),
    "rounding_adjustment": ("尾差调整", "四舍五入调整"),
    "cross_period_reversal_count": ("跨期红冲", "跨期冲红"),
    "cross_period_reversal": ("跨期红冲金额", "跨期红冲"),
    "unlinked_reversal_count": ("未关联红冲",),
    "zero_cost_line_count": ("零成本行",),
    "invalid_line_count": ("无效明细行", "异常行"),
    "unconfirmed_order_count": ("未确认订单", "待确认订单"),
    "confirmed_cost": ("已核成本", "确认成本", "总成本"),
    "gross_profit_one": ("已核毛利一", "毛利一", "毛利1", "毛利"),
    "gross_margin_one": ("已核毛利率", "毛利率", "已核毛利一", "毛利一", "已核毛利", "毛利"),
    "gross_profit": ("已核毛利", "毛利"),
    "gross_margin": ("毛利率", "已核毛利率", "已核毛利", "毛利"),
    "ar_balance": ("应收余额", "应收账款", "应收款", "应收", "欠款", "欠账"),
    "ar_net_balance": ("应收净额", "应收余额", "应收"),
    "balance": ("欠款", "应收余额", "应收账款", "应收", "余额"),
    "payment_receipt": ("回款金额", "收款金额", "实收金额", "回款", "收款", "实收"),
    "payment_receipt_count": (
        "回款笔数",
        "收款笔数",
        "实收笔数",
        "回款单",
        "收款单",
        "回款",
        "收款",
    ),
    "working_capital": ("经营资金占用", "资金占用"),
    "verified_inventory_subtotal": (
        "已核库存小计",
        "已核库存货值",
        "已核库存金额",
        "已核库存",
        "库存账面价值",
        "库存货值",
        "库存小计",
        "库存金额",
        "库存",
    ),
    "sellable_main_value": (
        "可售主仓货值",
        "可售库存货值",
        "可售主仓",
        "可售库存",
        "正常可售",
    ),
    "damaged_or_unsellable_value": (
        "残次不可售货值",
        "残次或不可售",
        "残次/不可售",
        "不可售库存",
        "残次库存",
        "残损库存",
        "不可售",
        "残次",
    ),
    "expired_in_sellable_value": ("可售仓过期货值", "过期库存货值", "过期货值"),
    "ap_net_balance": ("应付净额", "应付余额", "应付账款", "应付"),
    "payable_total": ("应付总额", "应付合计", "应付账款"),
    "prepayment_total": ("预付厂家款", "预付总额", "预付款", "预付"),
    "verified_payable_subtotal": (
        "已核应付小计",
        "已核应付总额",
        "已核应付",
        "应付小计",
        "应付毛额",
        "应付总额",
        "应付账款",
        "应付",
    ),
    "verified_prepayment_subtotal": (
        "已核预付小计",
        "已核预付总额",
        "已核预付",
        "预付厂家款",
        "预付小计",
        "预付毛额",
        "预付总额",
        "预付款",
        "预付",
    ),
    "payable": ("应付金额", "应付账款", "应付"),
    "prepayment": ("预付金额", "预付厂家款", "预付款", "预付"),
    "sellable_inventory_value": (
        "可售库存货值",
        "可售库存金额",
        "可售货值",
        "可售库存",
        "库存货值",
    ),
    "po_count": ("采购单数", "采购订单数", "采购单", "采购笔数"),
    "supplier_count": ("供应商数", "供应商家数", "家供应商", "供应商"),
    "total_po_amount": ("采购总额", "采购金额", "采购订单金额", "采购"),
    "known_inv_plus_ar_subtotal": (
        "库存加应收小计",
        "已知库存与应收小计",
        "库存与应收合计",
        "库存+应收",
        "资金占用小计",
    ),
    "ar_gross_debit": ("应收借方毛额", "应收毛额", "应收借方"),
    "ar_credit_balance": ("预收贷方余额", "应收贷方余额", "预收余额", "贷方余额"),
    "pending_aging_balance": ("待核账龄余额", "待核账龄金额", "账龄待核金额", "待核账龄"),
    "unverified_row_count": (
        "缺有效快照成本行",
        "未核成本库存行",
        "缺成本库存行",
        "未核库存行",
        "缺有效快照成本",
        "缺快照成本",
        "缺少有效快照成本",
        "未核行",
        "缺成本",
    ),
    "unverified_sku_count": (
        "缺有效快照成本SKU",
        "缺快照成本单品",
        "未核成本SKU",
        "缺成本SKU",
        "在库品项缺成本",
        "品项缺成本",
        "缺有效快照成本",
        "缺少有效快照成本",
        "缺快照成本",
        "缺库存成本",
        "缺成本",
        "个SKU",
        "款SKU",
    ),
    "missing_cost_skus": (
        "缺成本单品",
        "缺成本SKU",
        "缺成本商品",
        "在库缺成本",
        "缺快照成本",
        "缺成本",
    ),
    "unit_breakdowns_count": (
        "资金穿透主体",
        "应收门店数",
        "穿透主体数",
        "统计主体",
        "涉及门店",
        "核算主体",
    ),
    "total_alerts": ("安全底线预警", "底线预警总数", "预警总数", "安全预警", "预警条数", "预警"),
    "matching_alerts": ("匹配预警", "命中预警", "预警条数"),
    "critical_count": ("严重预警", "高危预警", "红线预警"),
    "sf_01_ar_overdue_or_credit_breach": (
        "应收超账期或授信击穿",
        "超账期或授信击穿",
        "授信击穿",
        "超账期",
    ),
    "sf_04_large_return_or_reversal": ("大额退货或红冲", "大额退货", "异常红冲"),
    "sf_06_verified_cost_inversion_and_near_expiry": (
        "成本倒挂与临期",
        "已核成本倒挂",
        "倒挂预警",
    ),
    "total_findings": (
        "主数据脏点",
        "脏数据总数",
        "异常主数据",
        "脏点总数",
        "主数据问题",
        "主数据异常",
        "脏点",
    ),
    "matching_findings": ("主数据脏点", "命中脏点", "主数据异常"),
    "affected_amount": ("涉及金额", "影响金额", "受影响金额", "异常金额"),
    "md_01_pack_conversion_missing": (
        "缺已确认包装换算",
        "包装换算缺失",
        "缺包装换算",
        "换算缺失",
        "包装换算",
    ),
    "md_03_unit_price_3x_mismatch": (
        "件/箱计价单位混用",
        "计价单位混用",
        "件箱混用",
        "单价异常",
        "倍价差",
        "单位混用",
    ),
    "md_04_spec_family_unmerged": ("规格族未合并", "同品多码", "规格未合并"),
    "md_06_duplicate_customer_candidate": ("疑似重复客户", "重复客户", "重名客户"),
    "md_07_missing_payment_term_or_role": (
        "缺合同账期或业态",
        "缺账期或角色",
        "缺合同账期",
        "未维护账期",
        "账期缺失",
    ),
    "median_interval_days": (
        "中位进货间隔",
        "平时进货间隔",
        "平均进货周期",
        "进货周期",
        "复购间隔",
        "复购周期",
        "平时每",
        "天进货",
    ),
    "days_since_last": (
        "未下单天数",
        "断货天数",
        "距上次下单",
        "天未下单",
        "天没下单",
        "未进货",
    ),
    "paid_line_count": ("正价销售行", "有偿销售行", "成交行数"),
    "costed_paid_line_count": ("有成本成交行", "已核成本成交行"),
    "gift_line_count": ("赠品行数", "搭赠行数", "赠品行"),
    "field_order_count": ("外勤订单数", "业务订单数"),
    "valid_assigned_order_count": ("有效归属订单", "已归属订单"),
    "uncategorized_terminal_count": ("缺原始业态终端", "未分类终端", "无业态终端"),
    "confirmed_return_count": ("已确认退货单", "退货单数", "退货单"),
    "goods_return_count": ("真实商品退货", "实物退货单", "商品退货单"),
    "peer_coverage": ("同行覆盖率", "同群铺货率", "同行铺货率"),
    "repurchase_activity": ("复购活跃度", "复购率"),
    "repurchase": ("复购率", "复购活跃度"),
    "monthly_sales_qty": ("月销量", "月出货量", "销量"),
    "est_boxes": ("折算箱数", "估算箱数", "箱数"),
    "net_margin": ("净毛利", "毛利额", "毛利"),
    "credit_limit": ("授信上限", "授信额度", "信用额度"),
    "total_fee": ("期间费用", "本期费用", "总费用", "费用"),
    "amount": (
        "应收累计",
        "应收余额",
        "应收",
        "欠款",
        "费用金额",
        "费用",
        "金额",
        "发生额",
        "支出",
        "开销",
        "构成",
        "其中",
    ),
    "share": (
        "退货占比",
        "占全公司退货",
        "占总退货",
        "占退货总额",
        "占比",
        "份额",
        "比重",
        "占",
        "退货金额",
        "退货",
        "销退",
    ),
    "return_share": (
        "退货占比",
        "占全公司退货",
        "占本公司退货",
        "占总退货",
        "占退货总额",
        "占整体退货",
        "占全部退货",
        "占退货",
        "占比",
        "份额",
        "比重",
        "占",
        "退货金额",
        "销退金额",
        "退货",
        "销退",
    ),
    "return_line_count": (
        "退货行数",
        "退货明细行",
        "退货明细",
        "退货记录",
        "退货笔数",
        "退货条数",
        "退货行",
    ),
    "inventory_value": ("库存货值", "库存金额", "库存账面价值"),
    "inventory_total": ("库存货值", "库存金额", "库存账面价值"),
    "missing_expiry_rows": (
        "未在源 ERP 维护效期",
        "未在源ERP维护效期",
        "未维护效期",
        "效期未维护",
        "缺少效期",
        "缺效期",
        "效期缺口",
        "效期缺失",
    ),
    "covered_rows": ("已维护效期", "效期覆盖行", "效期已维护", "效期覆盖", "覆盖行"),
    "total_rows": (
        "总行数",
        "总记录",
        "库存总行",
        "总库存行",
        "库存总计",
        "库存共计",
        "库存快照",
        "库存记录",
        "快照总行",
        "在库行",
        "总计",
        "共计",
    ),
    "in_stock_rows": ("在库品项", "有库存品项", "在库商品", "在库单品", "在库行", "在库"),
    "on_hand": (
        "账面库存",
        "现有库存",
        "当前库存",
        "积压库存",
        "积压数量",
        "在库数量",
        "库存数量",
        "库存量",
        "积压",
        "结存",
        "在库",
        "库存",
    ),
    "available": ("可用库存", "可售库存", "可用数量", "可用量", "可用"),
    "daily_avg_base_qty": ("日均销量", "日均动销", "日均出货", "日均"),
    "days_of_supply": ("可售天数", "周转天数", "库存天数", "够卖天数"),
    "days_to_expiry": ("距到期天数", "剩余效期", "剩余天数"),
    "zero_or_neg_stock_rows": ("零/负库存", "零负库存", "负库存", "零库存"),
    "unsellable_in_stock_rows": ("不可售在库", "不可售"),
    "sellable_in_stock_missing_rows": ("可售在库缺效期", "可售缺效期"),
    "stock_items_total_count": (
        "库存总品项",
        "库存品项",
        "在库品项",
        "库存单品",
        "库存商品",
        "库存SKU",
        "监控单品",
        "监控商品",
        "品项总数",
        "库存共计",
        "库存共",
    ),
    "loss_making_count": ("亏钱门店", "亏损门店", "亏钱客户", "亏损客户", "亏钱主体"),
    "loss_making_sku_count": ("亏钱商品", "亏损商品", "负毛利商品数", "负毛利商品"),
    "loss_making_total_gp1": (
        "亏损门店合计毛利",
        "亏损商品合计毛利",
        "亏损单品合计毛利",
        "亏损主体合计毛利",
        "合计负毛利",
        "负毛利合计",
        "亏损毛利合计",
        "毛利一合计",
        "毛利合计",
        "合计毛利",
        "亏损总额",
        "合计亏损",
        "亏损合计",
        "总亏损",
        "负毛利",
        "亏损毛利",
        "总毛利",
        "亏损额",
        "已核毛利一",
        "毛利一",
        "已核毛利",
        "毛利",
    ),
    "total_active_entities": (
        "有动销的单品",
        "有动销的商品",
        "有动销的门店",
        "有动销的终端",
        "有动销的客户",
        "有销量的单品",
        "有销量的商品",
        "开单主体",
        "开单门店",
        "开单商品",
        "开单单品",
        "开单客户",
        "开单区域",
        "终端门店",
        "真实终端",
        "活跃主体",
        "活跃门店",
        "活跃终端",
        "活跃商品",
        "活跃单品",
        "动销门店",
        "动销终端",
        "动销客户",
        "动销商品",
        "动销单品",
        "动销主体",
        "在售商品",
        "在售单品",
        "在售门店",
        "参评商品",
        "参评单品",
        "参评门店",
        "参评终端",
        "涉及商品",
        "涉及门店",
        "门店总数",
        "商品总数",
        "单品总数",
        "客户总数",
        "全部门店",
        "全部商品",
        "家门店中",
        "款商品中",
        "款单品中",
        "个单品中",
        "个商品中",
        "家客户中",
    ),
    "profitable_count": ("盈利门店", "盈利商品", "盈利客户", "盈利主体", "盈利", "赚钱"),
    "breakeven_zero_count": (
        "毛利一为零",
        "毛利为零",
        "毛利等于零",
        "毛利是零",
        "毛利为0",
        "真实持平",
        "持平门店",
        "持平商品",
        "持平主体",
        "持平",
        "盈亏平衡",
        "零毛利",
        "不赚不亏",
        "收支相抵",
        "打平",
    ),
    "pending_count": ("盈亏待核合计", "待核主体总数", "待核主体"),
    "pending_return_coverage_count": ("售后待核", "售后覆盖待核", "退货覆盖待核"),
    "verified_partial_gp1": ("已核部分毛利", "已核部分毛利一"),
    "pending_cost_only_count": (
        "缺进货成本",
        "缺采购成本",
        "无进货成本",
        "未录成本",
        "成本未录",
        "没有成本",
        "成本待补",
        "缺成本待核",
        "真实盈亏待核",
        "真实盈利待核",
        "盈亏待核",
        "盈利待核",
        "无法判定盈亏",
        "暂未判定",
        "无法确认",
        "未判定",
        "未维护成本",
        "无有效成本",
        "进价缺失",
        "进价待核",
        "无进价",
        "缺进价",
        "缺成本行",
        "缺成本",
        "成本待核",
        "成本未核",
        "缺少成本",
        "尚无成本",
        "无成本",
        "成本缺失",
        "未核成本",
        "未计入毛利",
        "未纳入毛利",
        "无法核算毛利",
    ),
    "partial_cost_count": (
        "部分成本覆盖",
        "成本部分覆盖",
        "未全覆盖",
        "未完全覆盖",
        "成本不全",
        "成本未全",
        "真实盈亏待核",
        "真实盈利待核",
        "盈亏待核",
        "盈利待核",
        "暂未判定",
        "无法确认",
        "未判定",
        "部分缺成本",
        "部分行缺成本",
        "部分成本待核",
        "部分覆盖",
        "缺成本行",
        "缺成本",
        "成本待核",
    ),
    "isolated_wholesale_count": (
        "二批批发户",
        "二批客户",
        "批发客户",
        "批发户",
        "批发商",
        "二批",
        "单独隔离",
        "已隔离",
        "隔离",
    ),
    "sub_distributor_count": ("二批批发户", "二批", "批发户"),
    "nonterminal_customer_count": ("非终端客户", "非终端户", "非终端"),
    "chain_hq_count": ("连锁总部", "总部客户", "总部"),
    "quadrant_total_count": ("四象限单品", "参评单品", "象限商品", "单品总数"),
    "store_triage_total_count": ("诊断门店", "分诊门店", "评估门店", "排查门店"),
    "unverified_cost_sku_count": ("成本未核单品", "未核成本单品", "缺成本单品"),
    "peer_gap_total_count": ("同行空白缺口", "同行空白", "空白缺口", "可卖未卖", "缺口"),
    "true_churn_total_count": ("真实流失", "真掉单", "掉单老店", "掉单门店", "掉单"),
    "muted_noise_total_count": ("节雨噪声", "节雨噪", "噪声"),
    "loss_isolated_sku_count": ("亏损隔离", "隔离商品", "负毛利隔离"),
    "unit_inversion_gap": (
        "每基本单位倒挂",
        "售价低于成本",
        "售价低于进价",
        "单价低于成本",
        "单价低于进价",
        "成本高于售价",
        "单件倒挂",
        "每件倒挂",
        "每罐倒挂",
        "每瓶倒挂",
        "每支倒挂",
        "每盒倒挂",
        "每袋倒挂",
        "单位倒挂",
        "倒挂差价",
        "倒挂价差",
        "进销差价",
        "倒挂金额",
        "低于成本",
        "低于进价",
        "比成本低",
        "比进价低",
        "单件亏",
        "每件亏",
        "每罐亏",
        "每支亏",
        "单支亏",
        "每瓶亏",
        "单瓶亏",
        "每盒亏",
        "单盒亏",
        "每包亏",
        "单包亏",
        "每袋亏",
        "每听亏",
        "每片亏",
        "单位亏损",
        "价差",
        "差价",
        "倒挂",
    ),
    "unit_price": (
        "成交单价",
        "销售单价",
        "出货单价",
        "开单单价",
        "供货单价",
        "结算单价",
        "折后单价",
        "出货价",
        "销售价",
        "开单价",
        "供货价",
        "结算价",
        "折后价",
        "批发价",
        "发售价",
        "成交价",
        "单价",
        "售价",
        "卖价",
        "批价",
    ),
    "unit_cost": (
        "单位成本",
        "成本单价",
        "进货单价",
        "采购单价",
        "拿货单价",
        "进货成本",
        "采购成本",
        "核算成本",
        "拿货价",
        "进货价",
        "采购价",
        "进价",
        "成本",
    ),
    "loss": (
        "单张单亏",
        "单笔亏损",
        "单笔倒挂",
        "本单亏损",
        "整单亏损",
        "涉及亏损",
        "单笔亏",
        "单亏",
        "倒挂亏损",
        "倒挂亏",
        "亏损金额",
        "亏损",
        "倒挂",
        "净亏",
        "亏了",
        "亏",
    ),
    "base_qty": (
        "基本数量",
        "销售数量",
        "出货数量",
        "倒挂数量",
        "涉及数量",
        "出货",
        "售出",
        "卖出",
        "数量",
        "销量",
        "件数",
        "罐",
        "支",
        "瓶",
        "盒",
        "袋",
        "片",
        "听",
        "包",
        "箱",
    ),
    "source_line_count": (
        "原单明细行",
        "涉及明细行",
        "倒挂明细行",
        "明细行数",
        "原单行数",
        "涉及行数",
        "明细行",
    ),
    "inversion_doc_count": (
        "倒挂单数",
        "倒挂订单",
        "倒挂笔数",
        "倒挂单据",
        "涉及订单",
        "涉及单据",
        "笔倒挂",
        "张倒挂",
        "单倒挂",
        "倒挂单",
        "涉及",
    ),
    "ordered_stores": ("开单门店", "下单门店", "进货门店"),
    "ordered_terminals": ("开单终端", "下单终端", "开单门店"),
    "covered_sales": ("已核成本销售", "覆盖销售额", "分母"),
    "monthly_fulfillment_cost_per_store": ("单店当前月均履约成本", "月均履约成本", "履约成本"),
    "monthly_fulfillment_cost": ("月履约成本", "配送成本", "配成本", "履约成本"),
    "target_gross_margin": ("目标毛利率",),
    "breakeven_monthly_sales": ("月保本销售额", "保本销售额", "保本线"),
    "store_monthly_breakeven_sales": ("月保本销售额", "保本销售额", "保本线"),
    "monthly_visits": ("月配", "每月拜访", "月度拜访", "月拜访"),
    "pending_aging_row_count": (
        "缺少应收账龄",
        "缺应收账龄",
        "待核账龄客户",
        "待核账龄行",
        "账龄待核行",
        "缺账龄",
        "待核账龄",
        "账龄待核",
    ),
    "pending_maturity_row_count": (
        "缺少到期节奏",
        "待核到期供应商",
        "待核到期",
        "缺到期",
    ),
    "overdue_total": ("逾期总额", "逾期金额", "逾期应收"),
    "overdue_ar_terminal_count": ("逾期门店", "逾期终端"),
    "high_risk_return_rate": (
        "高风险销退率",
        "高风险退货率",
        "危险线",
        "警戒线",
        "高风险",
        "销退率",
        "退货率",
    ),
    "concentrated_top1_return_share": (
        "单一头部客户退货占比",
        "头部客户退货占比",
        "头部退货集中度",
        "榜首退货占比",
        "第一大退货占比",
        "头部集中度",
        "退货集中度",
        "参考阈值",
        "警戒线",
        "危险线",
        "集中度",
        "退货占比",
        "阈值",
        "上限",
    ),
    "top1_return_share": (
        "单一头部客户退货占比",
        "头部退货集中度",
        "第一大客户退货占比",
        "榜首退货占比",
        "退货集中度",
        "占全公司退货",
        "占总退货",
        "占退货总额",
        "单一头部",
        "头部客户",
        "退货占比",
        "占比",
    ),
    "heavy_ar_to_sales": ("重压应收占月销比", "应收占月销比", "应收销售比", "应收占比"),
    "ar_to_sales": ("应收占月销比", "应收销售比", "应收占比"),
    "ar_to_monthly_sales": (
        "应收占月销比",
        "应收与当期销售额比",
        "当期销售额的",
        "应收销售比",
        "应收占比",
        "应收余额",
    ),
    "visit_delivery_cost": (
        "单次拜访配送成本",
        "单次配送成本",
        "拜访配送成本",
        "单次履约成本",
        "单次成本",
    ),
    "old_sku_monthly_gross_profit": ("老品月毛利", "原老品集合月毛利", "老品毛利"),
    "new_sku_unit_gross_profit": ("新品单件毛利", "单件毛利", "单位毛利"),
    "new_sku_entry_cost": ("新品入店投入", "入店投入", "进店费", "条码费"),
    "new_sku_breakeven_units": ("新品持平销量", "持平销量", "保本销量"),
    "new_sku_entry_recovery_units": ("入店投入回收销量", "回收销量", "回本销量"),
    "margin_reference_pct_points": (
        "毛利率健康区间",
        "毛利健康区间",
        "毛利率参考区间",
        "综合毛利率",
        "健康毛利率",
        "双层毛利",
        "毛利参考",
        "行业毛利率",
        "毛利水位",
        "健康区间",
        "参考区间",
        "健康线",
        "毛利率",
    ),
    "healthy_inventory_turnover_days": ("库存周转天数", "健康周转天数", "周转天数"),
    "turnover_reference_days": ("库存周转天数", "健康周转天数", "周转天数"),
    "healthy_ar_days": ("应收账期", "健康账期", "账期天数", "回款天数"),
    "ar_reference_days": ("应收账期", "健康账期", "账期天数", "回款天数"),
    "ar_sales_ratio_range": (
        "应收占月销比",
        "应收销售比",
        "月均净销售额",
        "月均销售额",
        "当期销售额",
        "应收余额",
        "健康区间",
        "倍",
    ),
}
_PERIOD_CURRENT_RE = re.compile(r"本期|本月|当期|当前期|当前|目前|本期数")
_PERIOD_BASELINE_RE = re.compile(r"上期|基期")
_PERIOD_PREVIOUS_MONTH_RE = re.compile(r"上月")
_PERIOD_LAST_YEAR_RE = re.compile(r"去年同期")
_PERIOD_TRANSITION_SPLIT_RE = re.compile(
    r"转为|跌至|降至|升至|增至|变为|跌到|降到|掉到|升到|涨到|跌为|降为|升为|变成|"
    r"滑落至|下滑至|下探至|回升至|→|->|—>|=>|对比|相比|相较|"
    r"而(?=\s*(?:本期|本月|当期|上期|基期|上月|去年|\d{1,2}\s*月|\d{4}-\d{2}))"
)
_CLAUSE_BREAK_RE = re.compile(r"[。；;！!\n，、·]|\s+/\s+|(?<!\d),|,(?!\d{3})")
_SENTENCE_BREAK_RE = re.compile(r"[。！!？?\n]")
_BUSINESS_OBJECT_EXPRESSION_RE = re.compile(
    r"门店|客户|商品|产品|区域|仓库|业务员|品牌|终端|供应商|[Ss][Kk][Uu]"
)
_OBJECT_EXPRESSION_RE = re.compile(
    r"门店|客户|商品|产品|区域|仓库|业务员|品牌|终端|供应商|[Ss][Kk][Uu]|本公司|我司|全公司"
)
_COMPANY_SCOPE_RE = re.compile(r"全公司|本公司|我司|公司整体|公司级|公司当前")
_COMPANY_AGGREGATE_RE = re.compile(
    r"(?:活跃|开单|动销|亏钱|亏损|盈利|赚钱|持平|真实持平|缺成本|无成本|有退货|退货|沉默|沉睡|"
    r"缺货(?:风险|预警)?|积压(?:风险|预警)?|临期(?:预警)?|过期|死库|滞销|无动销|零动销|健康|正常|"
    r"新开|新增|流失风险|流失预警|沉默预警|沉默/流失预警|复购超期|全部|所有|各|整体|合计|总计|共|共有|涉及)"
    r"的?\s*(?:门店|商品|单品|客户|区域|主体|终端|品项|[Ss][Kk][Uu])|"
    r"(?:亏钱|亏损|盈利|赚钱|真实持平|持平|缺成本(?:待核)?|动销|活跃|开单|沉默|沉睡|流失(?:风险|预警)?|"
    r"缺货(?:风险|预警)?|积压(?:风险|预警)?|临期(?:预警)?|过期|死库|滞销|无动销|复购超期)"
    r"[^，。；\n]{0,10}\d+\s*(?:家|款|个|位|组|条|项|笔|单|张)?"
    r"(?:门店|客户|商品|单品|区域|主体|终端|品项|[Ss][Kk][Uu])?|"
    r"\d+\s*(?:家|款|个|位|组|条|项|笔|单|张)\s*"
    r"(?:门店|客户|商品|单品|区域|主体|终端|品项|[Ss][Kk][Uu]|（店×品）|\(店×品\))|"
    r"门店数|客户数|商品数|单品数|终端基数|总终端|建档终端|终端总数|下单终端|从未下单|"
    r"在库品项|在库|未维护效期|缺效期|效期|库存(?:总|记录|快照|行|品项)|"
    r"二批(?:批发户)?|复购超期|铺货率|终端覆盖率|动销覆盖率|"
    r"(?:门店|终端|客户|商品|单品|产品|主体)[^，。；\n]{0,18}"
    r"(?:销售|毛销|退货|销退|净销|营收|订单|毛利|亏损|铺货|覆盖|缺货|积压|临期|合计|总计|共)"
)
_ANAPHORIC_OBJECT_RE = re.compile(
    r"(?:该|这|此|那)(?:家|款|个|位|条)?(?:门店|客户|商品|单品|产品|品项|区域|仓库|业务员|品牌|终端|[Ss][Kk][Uu]|品|店)"
)
_RANKING_BOUND_CLAUSE_RE = re.compile(
    r"(?:其余|其他|剩余|第\s*\d+\s*名(?:起|及?以后|开始)|从第\s*\d+\s*名(?:起|开始)|"
    r"除[^，。；\n]{1,24}外)[^。；\n]{0,28}"
    r"(?:均在|都在|全在|不超过|不高于|不低于|低于|小于|高于|大于|以内|以下|以上|不足|不到|降至|骤降|断层)|"
    r"(?:部分|个别|少数|有的|有些|若干)(?:门店|客户|商品|单品|终端|品项)[^。；\n]{0,28}"
    r"(?:出现|存在|高达|最高达|达|超|极端)"
)
_RANK_INDEX_PATH_RE = re.compile(
    r"\.(?:items|top_return_stores|store_returns|top_return_customers|"
    r"top_return_products|rep_items|top_products_by_net_sales)\[(\d+)\]\."
)
_CN_RANK_MAP: dict[str, int] = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def _extract_rank_indices(text: str) -> set[int]:
    indices: set[int] = set()
    if re.search(
        r"(?:榜首|首位|头名|头号|头部门店|头部客户|头部大户|头部单品|头部商品|"
        r"单一头部|单一客户|单一大户|单一单品|单一商品|单家客户|单家门店|单款商品|单款单品|"
        r"头家|最大一家|最大客户|最大门店|最大单品|最大商品|第一大|[tT][oO][pP]\s*1\b|"
        r"(?:退货|亏损|亏钱|毛利|销售|净销|欠款|逾期)(?:额|金额)?(?:最高|最多|最大|第一))",
        text,
    ):
        indices.add(0)
    for m in re.finditer(
        r"(?:排(?:名)?第?\s*(\d{1,2}|[一二三四五六七八九十])|"
        r"第\s*(\d{1,2}|[一二三四五六七八九十])\s*(?:名|位|大|家|款|个))",
        text,
    ):
        raw = m.group(1) or m.group(2) or ""
        val = int(raw) if raw.isdigit() else _CN_RANK_MAP.get(raw, 0)
        if 1 <= val <= 20:
            indices.add(val - 1)
    return indices
_NAMED_OBJECT_RE = re.compile(
    r"(?:门店|客户|商品|产品|区域|仓库|业务员|品牌|终端|供应商)"
    r"[A-Za-z][A-Za-z0-9_-]*|[A-Za-z][A-Za-z0-9_-]*(?:门店|客户|商品|产品)|"
    r"[Ss][Kk][Uu][-_]?[A-Za-z0-9_-]+"
)
_COMPANY_FACT_RE = re.compile(r"本公司|我司|公司实际|公司当前|实际|账本|经营事实")
_SCENARIO_RE = re.compile(
    r"保本|情景|测算|模拟|目标毛利率|目标情景|模拟目标|如果|若按|按[^，。；\n]{0,16}方案|双周配|月配"
)
_SCENARIO_CLAIM_RE = re.compile(
    r"保本(?:线|销售额|销量|情景|月销)|情景(?:测算|模拟|销售额|毛利)|"
    r"目标毛利率|目标情景|模拟目标|若按|双周配|月配"
)
_KNOWLEDGE_RE = re.compile(
    r"行业|同行|专家|参考|阈值|水位|健康区间|健康线|警戒线|红线|高危(?:失血|线)?|危险线|"
    r"常规(?:快消)?流通|一般不超过|benchmark|知识",
    re.I,
)
_BENCHMARK_NOUN_RE = re.compile(r"行业|同行|健康区间|健康线|benchmark", re.I)
_HYPOTHESIS_RE = re.compile(r"可能|待验证|推测|假设原因|猜想|或许")
_COMPARISON_SPLIT_RE = re.compile(
    r"高于|低于|超过|远超|超出|已超|大幅超|显著超|严重超|高出|越过|突破|跌破|偏离|背离|触及|未达|达不到|"
    r"优于|弱于|差于|不及|不到|对比|相比之下|相比|相较|对照|参照|衡量|标准看|标准下|视角看|视角下"
)


_ENTITY_PAREN_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"（[^（）]{8,}）"),
    re.compile(r"\([^()]{8,}\)"),
    re.compile(r"（[^（）]{6,}$"),
    re.compile(r"\([^()]{6,}$"),
)
_DOMAIN_INNER_PAREN_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"（([^（）]{2,})）"),
    re.compile(r"\(([^()]{2,})\)"),
    re.compile(r"（([^（）]{2,})$"),
    re.compile(r"\(([^()]{2,})$"),
)
_DOMAIN_BLANK_PAREN_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"（[^（）]{4,}）"),
    re.compile(r"\([^()]{4,}\)"),
    re.compile(r"（[^（）]{4,}$"),
    re.compile(r"\([^()]{4,}$"),
)


def _fast_find_entity_pos(
    haystack: str, haystack_lower: str, needle: str, *, last: bool = False
) -> int:
    if needle.isdigit():
        if needle not in haystack:
            return -1
        matches = list(
            re.finditer(
                rf"(?<![0-9.,¥￥$-]){re.escape(needle)}(?![0-9.,%％元万亿])",
                haystack,
            )
        )
        if not matches:
            return -1
        return matches[-1].start() if last else matches[0].start()
    n_low = needle.lower()
    if len(haystack_lower) == len(haystack) and len(n_low) == len(needle):
        return haystack_lower.rfind(n_low) if last else haystack_lower.find(n_low)
    matches = list(re.finditer(re.escape(needle), haystack, re.IGNORECASE))
    if not matches:
        return -1
    return matches[-1].start() if last else matches[0].start()


def _clause_context(source: str, start: int, end: int) -> tuple[str, int]:
    left = 0
    for match in _CLAUSE_BREAK_RE.finditer(source, 0, start):
        left = match.end()
    right_match = _CLAUSE_BREAK_RE.search(source, end)
    right = right_match.start() if right_match else len(source)
    return source[left:right], start - left


def _sentence_prefix(source: str, start: int) -> str:
    left = 0
    for match in _SENTENCE_BREAK_RE.finditer(source, 0, start):
        left = match.end()
    return source[left:start]


def _canonical_metric(key: str) -> str:
    for suffix in ("_cents", "_yuan"):
        if key.endswith(suffix):
            return key[: -len(suffix)]
    for suffix in ("_pct", "_ratio", "_fraction"):
        if key.endswith(suffix):
            return key[: -len(suffix)]
    return key


def _aliases_for_metric(metric_key: str) -> tuple[str, ...]:
    canonical = _canonical_metric(metric_key)
    if canonical.endswith(("_diff_pp", "_delta_pp")):
        return ("差值", "变化", "变动", "增减", "环比", "同比", "百分点", "个点")
    if canonical.endswith(("_diff", "_delta")) or canonical.startswith("delta_"):
        return (
            "差额",
            "差值",
            "增量",
            "减量",
            "增减",
            "变化",
            "变动",
            "环比",
            "同比",
            "多卖",
            "少卖",
            "净增",
            "净减",
        )
    direct = _METRIC_ALIASES.get(canonical)
    if direct is not None:
        return direct
    if canonical.startswith("healthy_return_rate_"):
        return ("健康区间", "健康线", "健康水位", "销退率", "退货率")
    if canonical.endswith("_net_sales") or canonical.startswith("net_sales_"):
        return _METRIC_ALIASES["net_sales"]
    if canonical.endswith("_gross_margin_one") or canonical.startswith("gross_margin_one_"):
        return _METRIC_ALIASES["gross_margin_one"]
    if canonical.endswith("_gross_profit_one") or canonical.startswith("gross_profit_one_"):
        return _METRIC_ALIASES["gross_profit_one"]
    if canonical.endswith("_returns") or canonical.startswith("returns_"):
        return _METRIC_ALIASES["returns"]
    if canonical.endswith("_return_rate") or canonical.startswith("return_rate_"):
        return _METRIC_ALIASES["return_rate"]
    if canonical.endswith("_order_count") or canonical.startswith("order_count_"):
        return _METRIC_ALIASES["order_count"]
    if canonical.endswith("_share") or canonical.startswith("share_"):
        return _METRIC_ALIASES["share"]
    return ()


def _aliases_for_entry(entry: EvidenceEntry) -> tuple[str, ...]:
    pop_dim = dict(entry.qualifiers).get("population_entity_dim", "")
    if entry.metric_key == "loss_making_count" and pop_dim:
        if pop_dim in {"sku", "product"}:
            return (
                "动销商品亏损",
                "动销单品亏损",
                "开单商品亏损",
                "在售商品亏损",
                "动销商品负毛利",
                "动销单品负毛利",
                "款商品亏损",
                "款单品亏损",
                "个单品亏损",
                "亏钱商品",
                "亏损商品",
                "负毛利商品",
                "亏钱单品",
                "亏损单品",
                "负毛利单品",
                "亏钱品项",
                "亏损品项",
                "负毛利品项",
                "亏钱主体",
                "毛利为负",
                "负毛利",
                "亏钱",
                "亏损",
            )
        if pop_dim == "store":
            return (
                "动销门店亏损",
                "活跃门店亏损",
                "开单门店亏损",
                "家门店亏损",
                "家终端亏损",
                "亏钱门店",
                "亏损门店",
                "负毛利门店",
                "亏钱终端",
                "亏钱主体",
                "毛利为负",
                "负毛利",
                "亏钱",
                "亏损",
            )
        if pop_dim == "customer_all":
            return (
                "亏钱客户",
                "亏损客户",
                "亏钱门店",
                "亏损门店",
                "亏钱主体",
                "毛利为负",
                "负毛利",
                "亏钱",
                "亏损",
            )
        if pop_dim == "region":
            return (
                "亏钱区域",
                "亏损区域",
                "负毛利区域",
                "亏钱片区",
                "亏钱主体",
                "毛利为负",
                "负毛利",
                "亏钱",
                "亏损",
            )
    base_aliases = _aliases_for_metric(entry.metric_key)
    if entry.entity_dim in {"fee_type", "module"} and entry.entity_names:
        base_aliases = (*entry.entity_names, *base_aliases)
    elif (
        (".dimension_week_matrix[" in entry.json_path and entry.metric_key == "total_yuan")
        or (".route_distribution[" in entry.json_path and entry.metric_key == "net_sales_yuan")
    ):
        base_aliases = ("片区", "线路", "区域", *base_aliases)
    if (
        _canonical_metric(entry.metric_key)
        in {
            "gross_profit_one",
            "gross_profit",
            "current_gross_margin",
            "gross_margin_one",
            "gross_margin",
        }
        and entry.value < 0
    ):
        return (*base_aliases, "亏损金额", "亏损额", "亏损率", "负毛利", "亏损", "亏钱", "亏")
    return base_aliases


def _unit_for_key(key: str, value: Any) -> str:
    lowered = key.lower()
    if lowered in {"healthy_return_rate_range", "margin_reference_pct_points"}:
        return "percent"
    if lowered.endswith("_cents"):
        return "cents"
    if lowered.endswith(("_yuan", "_gross_profit")):
        return "yuan"
    if lowered.endswith(("_pct", "_pct_points")):
        return "percent"
    if lowered.endswith("_rate"):
        if isinstance(value, (int, float, Decimal, str)) and not isinstance(value, bool):
            try:
                if abs(Decimal(str(value).strip())) <= 1:
                    return "ratio"
            except InvalidOperation:
                pass
        return "percent"
    if lowered.endswith(("_ratio", "_ratio_range")):
        return "ratio"
    if lowered.endswith("_fraction"):
        return "fraction"
    if lowered.endswith("_rows"):
        return "row"
    if _COUNT_KEY_RE.search(lowered) or lowered in {"monthly_visits", "active_stores"}:
        return "count"
    if isinstance(value, int) and not isinstance(value, bool):
        return "count"
    return "number"


def _path_key(parent: str, key: str) -> str:
    if _SIMPLE_PATH_KEY_RE.fullmatch(key):
        return f"{parent}.{key}"
    escaped = key.replace("\\", "\\\\").replace("'", "\\'")
    return f"{parent}['{escaped}']"


def _money_value(text: str, key: str) -> Decimal | None:
    matches = list(_MONEY_RE.finditer(text))
    if matches:
        exact_yuan = next((m for m in matches if m.group(2) == "元"), matches[0])
        value = Decimal(exact_yuan.group(1).replace(",", ""))
        if exact_yuan.group(2) == "万元":
            value *= Decimal(10_000)
        elif exact_yuan.group(2) == "亿元":
            value *= Decimal(100_000_000)
        return value
    if _DECIMAL_RE.fullmatch(text.strip()):
        return Decimal(text.strip())
    return None


def _collect_row_names(row: Mapping[str, Any], *extra: str) -> tuple[str, ...]:
    candidates: list[str] = []

    def _push(txt: str) -> None:
        if len(txt) <= 1:
            return
        if txt.isdigit() and len(txt) < 6:
            return
        variants = [txt]
        stripped_corp = re.sub(r"(?:有限责任|有限)公司$", "", txt).strip()
        if len(stripped_corp) >= 4 and stripped_corp != txt:
            variants.append(stripped_corp)
            if stripped_corp.endswith("供应链管理") and len(stripped_corp) - 2 >= 4:
                sc_short = stripped_corp[:-2].strip()
                if sc_short not in variants:
                    variants.append(sc_short)
            cur = stripped_corp
            while True:
                nxt = re.sub(
                    r"(?:供应链管理|供应链|物流配送|物流|商贸|贸易|商号|配送|实业|商业|电子商务)$",
                    "",
                    cur,
                ).strip()
                if len(nxt) < 4 or nxt == cur:
                    break
                if nxt not in variants:
                    variants.append(nxt)
                cur = nxt
            if "供销" in stripped_corp:
                gx_idx = stripped_corp.find("供销")
                gx_prefix = stripped_corp[: gx_idx + 2].strip()
                if len(gx_prefix) >= 4 and gx_prefix not in variants:
                    variants.append(gx_prefix)
                after_gx = cur[cur.find("供销") + 2 :].strip() if "供销" in cur else ""
                if len(after_gx) >= 4 and after_gx not in variants:
                    variants.append(after_gx)
        stripped_spec = re.sub(
            r"(?:中国)?\s*\d+(?:\.\d+)?\s*(?:[mM][lL]|[lL]|[kK]?[gG]|克|毫升|升)"
            r"(?:\s*[*×xX]\s*\d+)*$",
            "",
            txt,
        ).strip()
        if len(stripped_spec) >= 6 and stripped_spec != txt:
            variants.append(stripped_spec)
        stripped_code = re.sub(r"^\d{3,6}(?=[\u4e00-\u9fffA-Za-z])", "", txt).strip()
        if len(stripped_code) >= 4 and stripped_code != txt:
            variants.append(stripped_code)
        stripped_wh = re.sub(r"(?:大理仓|总仓|分仓|中心仓|配送仓)$", "", txt).strip()
        if len(stripped_wh) >= 4 and stripped_wh != txt and stripped_wh not in variants:
            variants.append(stripped_wh)
        for geo_prefix in (
            "云南省",
            "云南",
            "大理州",
            "大理市",
            "洱源县",
            "祥云县",
            "宾川县",
            "弥渡县",
            "南涧县",
            "巍山县",
            "永平县",
            "云龙县",
            "剑川县",
            "鹤庆县",
            "南涧",
            "喜洲",
            "江尾",
            "大理",
            "丽江",
            "洱源",
            "祥云",
            "宾川",
            "弥渡",
            "巍山",
            "永平",
            "云龙",
            "剑川",
            "鹤庆",
            "凤仪",
            "上关",
            "长沙",
        ):
            for base_v in list(variants):
                rem_len = len(base_v) - len(geo_prefix)
                if base_v.startswith(geo_prefix) and (
                    rem_len >= 3
                    or (
                        rem_len == 2
                        and not base_v.endswith(
                            (
                                "超市",
                                "商店",
                                "商行",
                                "副食",
                                "百货",
                                "分仓",
                                "总仓",
                                "门店",
                                "客户",
                                "药房",
                                "便利",
                                "批发",
                            )
                        )
                    )
                ):
                    geo_stripped = base_v[len(geo_prefix) :].strip()
                    if geo_stripped not in variants:
                        variants.append(geo_stripped)
        for base_v in list(variants):
            if base_v.endswith(("生活超市", "综合超市", "百货超市")) and len(base_v) >= 6:
                short_mkt = f"{base_v[:-4]}超市"
                if short_mkt not in variants:
                    variants.append(short_mkt)
            no_mkt = re.sub(r"(?:生活超市|综合超市|百货超市|大卖场)$", "", base_v).strip()
            if len(no_mkt) >= 4 and no_mkt != base_v and no_mkt not in variants:
                variants.append(no_mkt)
        for quoted in re.findall(r"「([^」]{2,40})」", txt):
            q_clean = quoted.strip()
            if len(q_clean) >= 2 and q_clean not in variants:
                variants.append(q_clean)
        if ("(" in txt or "（" in txt) and "植物饮料" in txt:
            short_prod = txt.replace("植物饮料", "").strip()
            if len(short_prod) >= 6:
                variants.append(short_prod)
            if "凉茶植物饮料" in txt:
                shorter_prod = txt.replace("凉茶植物饮料", "").strip()
                if len(shorter_prod) >= 5 and shorter_prod not in variants:
                    variants.append(shorter_prod)
            for pv in list(variants):
                no_can = re.sub(r"铝罐(?=[)）])", "", pv)
                if no_can != pv and len(no_can) >= 5 and no_can not in variants:
                    variants.append(no_can)
            for pv in list(variants):
                if "(" in pv or "（" in pv:
                    unparen = re.sub(r"\s*[（(]([^）)]+)[）)]", r"\1", pv).strip()
                    spaced_unparen = re.sub(r"\s*[（(]([^）)]+)[）)]", r" \1", pv).strip()
                    for up in (unparen, spaced_unparen):
                        if len(up) >= 5 and up not in variants:
                            variants.append(up)
        if "中国" in txt and re.search(r"中国\s*\d+\s*(?:g|kg|ml|mL|L)\b", txt):
            short_cn = re.sub(r"中国(?=\s*\d+\s*(?:g|kg|ml|mL|L)\b)", "", txt).strip()
            if len(short_cn) >= 6:
                variants.append(short_cn)
                spaced_cn = re.sub(
                    r"(?<=[\u4e00-\u9fff])(?=\d+\s*(?:g|kg|ml|mL|L)\b)", " ", short_cn
                )
                if spaced_cn != short_cn:
                    variants.append(spaced_cn)
                paren_cn = re.sub(
                    r"(?<=[\u4e00-\u9fff])(\d+\s*(?:g|kg|ml|mL|L))$", r"(\1)", short_cn
                )
                if paren_cn != short_cn:
                    variants.append(paren_cn)
        if "双重薄荷牙膏" in txt:
            for base_txt in list(variants):
                if "双重薄荷牙膏" in base_txt:
                    v_short1 = base_txt.replace("双重薄荷", "").strip()
                    v_short2 = base_txt.replace("双重薄荷牙膏", "双重薄荷").strip()
                    for vs in (v_short1, v_short2):
                        if len(vs) >= 4 and vs not in variants:
                            variants.append(vs)
        expanded_variants = list(variants)
        for v in list(variants):
            if "*" in v:
                expanded_variants.append(v.replace("*", "×"))
            if "×" in v:
                expanded_variants.append(v.replace("×", "*"))
            swapped = re.sub(
                r"(\d+)\s*[*×]\s*(\d+(?:\.\d+)?\s*(?:mL|ml|ML|L|g|kg|G|KG))",
                r"\2*\1",
                v,
            )
            if swapped != v:
                expanded_variants.append(swapped)
                expanded_variants.append(swapped.replace("*", "×"))
        for v in expanded_variants:
            candidates.append(v)
            if "(" in v or ")" in v:
                candidates.append(v.replace("(", "（").replace(")", "）"))
            if "（" in v or "）" in v:
                candidates.append(v.replace("（", "(").replace("）", ")"))

    for key in (
        "store_name",
        "customer_name",
        "product_name",
        "region_name",
        "route_name",
        "rep_name",
        "sales_rep_name",
        "warehouse_name",
        "unit_name",
        "doc_no",
        "order_no",
        "return_no",
        "name",
        "title",
    ):
        val = row.get(key)
        if val not in (None, ""):
            _push(str(val).strip())
    for item in extra:
        _push(str(item or "").strip())
    return tuple(dict.fromkeys(candidates))


def _entity_from_row(
    row: Mapping[str, Any], path: str = ""
) -> tuple[str, str, tuple[str, ...]]:
    if ".top_return_customers" in path:
        display_text = str(row.get("customer_name") or row.get("store_key") or "").strip()
        key_text = str(row.get("customer_id") or row.get("store_key") or display_text).strip()
        names = _collect_row_names(row, display_text, key_text)
        return "customer", key_text, names
    if ".store_returns" in path or ".top_return_stores" in path:
        display_text = str(row.get("store_name") or row.get("store_key") or "").strip()
        key_text = str(row.get("store_key") or display_text).strip()
        names = _collect_row_names(row, display_text, key_text)
        return "store", key_text, names
    role_hint = str(row.get("customer_role") or row.get("customer_type") or "").strip().lower()
    if role_hint == "sub_distributor" or (
        row.get("store_name") in (None, "") and row.get("customer_name") not in (None, "")
    ):
        display_text = str(
            row.get("customer_name") or row.get("name") or row.get("store_key") or ""
        ).strip()
        key_text = str(
            row.get("customer_id")
            or row.get("canonical_key")
            or row.get("store_key")
            or display_text
        ).strip()
        if display_text or key_text:
            return "customer", key_text, _collect_row_names(row, display_text, key_text)
    for dim, display_key, key_candidates in _ENTITY_KEYS:
        display = row.get(display_key)
        key = next((row.get(k) for k in key_candidates if row.get(k) not in (None, "")), None)
        if display in (None, "") and key in (None, ""):
            continue
        display_text = str(display if display not in (None, "") else key).strip()
        key_text = str(key if key not in (None, "") else display).strip()
        names = _collect_row_names(row, display_text, key_text)
        return dim, key_text, names
    if row.get("week_label") not in (None, "") or row.get("week") not in (None, ""):
        wk_raw = str(row.get("week_label") or row.get("week") or "").strip()
        wk_extras = [wk_raw]
        m_wk = re.search(r"[Ww](\d{1,2})\b", wk_raw)
        if m_wk:
            wn = m_wk.group(1)
            wk_extras.extend([f"W{wn}", f"w{wn}", f"第{int(wn)}周"])
        ws = str(row.get("week_start") or "").strip()
        we = str(row.get("week_end") or "").strip()
        if len(ws) == 10 and len(we) == 10:
            wk_extras.extend([f"{ws[5:]}~{we[5:]}", f"{ws[5:]}至{we[5:]}"])
            try:
                m1, d1 = int(ws[5:7]), int(ws[8:10])
                m2, d2 = int(we[5:7]), int(we[8:10])
                wk_extras.extend(
                    [
                        f"{m1}月{d1}日至{m2}月{d2}日",
                        f"{m1}月{d1}日到{m2}月{d2}日",
                        f"{m1}月{d1}日~{m2}月{d2}日",
                        f"{m1}月{d1}日-{m2}月{d2}日",
                    ]
                )
            except ValueError:
                pass
        return "week", wk_raw, _collect_row_names(row, *wk_extras)
    if ".fee_mix" in path and row.get("label") not in (None, ""):
        lbl = str(row["label"]).strip()
        if lbl:
            if lbl in {"其他", "其它"}:
                return (
                    "fee_type",
                    lbl,
                    ("其他费用", "其他支出", "其他开销", "其他项", "其它费用"),
                )
            return "fee_type", lbl, _collect_row_names(row, lbl)
    if "safety_floor.alerts[" in path and row.get("detail") not in (None, ""):
        m_subj = re.search(r"结算主体\s+(\S+)\s+", str(row["detail"]))
        if m_subj:
            subj = m_subj.group(1).strip()
            key_txt = str(row.get("billing_customer_id") or subj).strip()
            return "customer", key_txt, _collect_row_names(row, subj, key_txt)
    if row.get("entity_type") not in (None, "") and row.get("entity_key") not in (None, ""):
        e_type = str(row["entity_type"]).strip()
        e_key = str(row["entity_key"]).strip()
        parts = [p.strip() for p in e_key.split("/") if len(p.strip()) >= 2]
        return e_type, e_key, _collect_row_names(row, e_key, *parts)
    for aux_dim, aux_keys in (
        ("bucket", ("bucket_key", "bucket_label", "aging_bucket", "age_bucket", "bucket")),
        ("fee_type", ("fee_type", "expense_type", "fee_category", "item_name", "type_label")),
        ("segment", ("quadrant", "tier", "segment", "level_label")),
        ("module", ("table_name", "domain", "module", "dimension", "title", "label")),
    ):
        aux_val = next((row.get(k) for k in aux_keys if row.get(k) not in (None, "")), None)
        if aux_val is not None:
            aux_txt = str(aux_val).strip()
            if aux_txt:
                return aux_dim, aux_txt, _collect_row_names(row, aux_txt)
    if row.get("name") not in (None, ""):
        name_txt = str(row["name"]).strip()
        return "entity", name_txt, _collect_row_names(row, name_txt)
    frequency = str(row.get("frequency_code") or "").strip()
    if frequency:
        label = _FREQUENCY_LABELS.get(frequency, frequency)
        return "scenario", frequency, (label, frequency)
    return "unknown", "", ()


def _scope_entity(
    args: Mapping[str, Any], projected: Mapping[str, Any] | None = None
) -> tuple[str, str, tuple[str, ...]]:
    if args.get("campaign_id"):
        value = str(args["campaign_id"])
        return "campaign", value, (value,)
    if args.get("sku") or args.get("canonical_sku"):
        value = str(args.get("sku") or args["canonical_sku"])
        return "product", value, (value,)
    if args.get("category"):
        value = str(args["category"])
        return "category", value, (value,)
    if args.get("dim_node"):
        value = str(args["dim_node"])
        return str(args.get("dim_key") or "dimension"), value, (value,)
    if args.get("keyword"):
        value = str(args["keyword"])
        return "keyword", value, (value,)
    if projected is not None:
        nested = projected.get("data")
        root_has_entity = bool(projected.get("entity_dim") and projected.get("entity_key"))
        metadata = (
            projected
            if root_has_entity or not isinstance(nested, Mapping)
            else nested
        )
        entity_dim = str(metadata.get("entity_dim") or "").strip()
        entity_key = str(metadata.get("entity_key") or "").strip()
        if entity_dim and entity_key:
            entity_name = str(metadata.get("entity_name") or "").strip()
            names = tuple(dict.fromkeys(name for name in (entity_key, entity_name) if name))
            return entity_dim, entity_key, names
    return "company", "company", ()


def _find_metadata(node: Any, keys: frozenset[str], depth: int = 0) -> str:
    if depth > 6:
        return ""
    if isinstance(node, Mapping):
        for key, value in node.items():
            if str(key) in keys and value not in (None, "") and not isinstance(value, (dict, list)):
                return str(value)
        for value in node.values():
            found = _find_metadata(value, keys, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for value in node[:5]:
            found = _find_metadata(value, keys, depth + 1)
            if found:
                return found
    return ""


def _domain_for_path(
    tool: str, path: str, args: Mapping[str, Any] | None = None
) -> EvidenceDomain:
    lowered = path.lower()
    if tool == "query_advisor_knowledge":
        return "knowledge_reference"
    if (
        tool == "run_growth_meta_diagnosis"
        and "credit_limit" in lowered
        and (args or {}).get("scenario_credit_limit_yuan") is not None
        and (args or {}).get("credit_limit_cents") is None
    ):
        return "derived_scenario"
    if any(word in lowered for word in ("hypothesis", "hypotheses", "candidate_cause")):
        return "hypothesis"
    if "breakeven_zero_count" not in lowered and any(
        word in lowered for word in ("scenario", "breakeven", "what_if", "simulation")
    ):
        return "derived_scenario"
    if tool.startswith("expert_mcp_"):
        if any(
            marker in lowered
            for marker in ("benchmark", "reference_thresholds", "sku_btkq_framework")
        ):
            return "knowledge_reference"
        if lowered.startswith(("$.input_ratios.", "$.input_parameters.")):
            metric = path.rsplit(".", 1)[-1].split("[", 1)[0]
            derived = (args or {}).get("derived_from")
            if isinstance(derived, Mapping) and metric in derived:
                return "ledger_fact"
            return (
                "derived_scenario"
                if tool == "expert_mcp_store_breakeven_and_sku_btkq"
                else "knowledge_reference"
            )
        return (
            "derived_scenario"
            if tool == "expert_mcp_store_breakeven_and_sku_btkq"
            else "knowledge_reference"
        )
    return "ledger_fact"


@dataclass(frozen=True)
class EvidenceEntry:
    tenant_id: str
    role: str
    user_id: str
    period_start: str
    period_end: str
    as_of: str
    data_epoch: str
    entity_dim: str
    entity_key: str
    entity_names: tuple[str, ...]
    metric_key: str
    unit: str
    tool: str
    json_path: str
    evidence_domain: EvidenceDomain
    value: Decimal
    qualifiers: tuple[tuple[str, str], ...] = ()
    allow_implicit: bool = False

    @property
    def period(self) -> tuple[str, str, str]:
        return self.period_start, self.period_end, self.as_of


@dataclass(frozen=True)
class EvidenceRejection:
    problem_code: str
    metric_key: str
    json_path: str
    rejected_token: str


@dataclass
class _WalkContext:
    entity_dim: str
    entity_key: str
    entity_names: tuple[str, ...]
    period_start: str
    period_end: str
    as_of: str
    qualifiers: tuple[tuple[str, str], ...] = ()
    allow_implicit: bool = False

    @property
    def period(self) -> tuple[str, str, str]:
        return self.period_start, self.period_end, self.as_of


@dataclass
class EvidenceRegistry:
    tenant_id: str
    role: str
    user_id: str
    default_period_start: str = ""
    default_period_end: str = ""
    default_as_of: str = ""
    entries: list[EvidenceEntry] = field(default_factory=list)
    _entry_keys: set[tuple[Any, ...]] = field(default_factory=set)
    baseline_periods: set[tuple[str, str]] = field(default_factory=set)

    @property
    def default_period(self) -> tuple[str, str, str]:
        return self.default_period_start, self.default_period_end, self.default_as_of

    def register_projection(
        self,
        tool: str,
        content: str,
        args: Mapping[str, Any],
        *,
        evidence_domain: EvidenceDomain | None = None,
    ) -> int:
        try:
            projected = json.loads(content)
        except (TypeError, ValueError):
            return 0
        if not isinstance(projected, Mapping) or projected.get("error"):
            return 0
        period_start = str(args.get("period_start") or "")
        period_end = str(args.get("period_end") or "")
        baseline_start = str(args.get("baseline_start") or "")
        baseline_end = str(args.get("baseline_end") or "")
        if baseline_start and baseline_end:
            self.baseline_periods.add((baseline_start, baseline_end))
        as_of = str(
            args.get("as_of_date")
            or _find_metadata(projected, frozenset({"as_of_date", "as_of", "cutoff_at"}))
        )
        def _month_bounds(val: Any) -> tuple[str, str]:
            if isinstance(val, Mapping):
                ps = str(val.get("period_start") or val.get("start") or "")
                pe = str(val.get("period_end") or val.get("end") or "")
                return (ps, pe) if (ps and pe) else ("", "")
            txt = str(val or "").strip()
            if ".." in txt:
                left_s, right_s = txt.split("..", 1)
                try:
                    d_left = date.fromisoformat(left_s.strip())
                    d_right = date.fromisoformat(right_s.strip())
                    return d_left.isoformat(), (d_right + timedelta(days=1)).isoformat()
                except ValueError:
                    return "", ""
            if re.fullmatch(r"\d{4}-\d{2}", txt):
                try:
                    ms = date.fromisoformat(f"{txt}-01")
                    nm = (ms.replace(day=28) + timedelta(days=4)).replace(day=1)
                    return ms.isoformat(), nm.isoformat()
                except ValueError:
                    return "", ""
            return "", ""

        walk_args: dict[str, Any] = dict(args)
        payload_data = projected.get("data")
        payload_body = payload_data if isinstance(payload_data, Mapping) else projected
        if not period_start and not period_end:
            for candidate in (
                args.get("current_period"),
                payload_body.get("current_period") if isinstance(payload_body, Mapping) else None,
                payload_body.get("period") if isinstance(payload_body, Mapping) else None,
            ):
                p_start, p_end = _month_bounds(candidate)
                if p_start and p_end:
                    if (
                        tool == "get_gross_margin_waterfall"
                        and self.default_period_start
                        and self.default_period_end
                        and p_start[:7] == self.default_period_start[:7]
                    ):
                        period_start = self.default_period_start
                        period_end = self.default_period_end
                        if not as_of and self.default_as_of:
                            as_of = self.default_as_of
                    else:
                        period_start, period_end = p_start, p_end
                    break
        for b_cand in (
            args.get("baseline_period"),
            payload_body.get("baseline_period") if isinstance(payload_body, Mapping) else None,
        ):
            b_start, b_end = _month_bounds(b_cand)
            if b_start and b_end:
                self.baseline_periods.add((b_start, b_end))
                walk_args["_baseline_period"] = (b_start, b_end)
                break
        if tool == "get_roi_analysis":
            roi_data = projected.get("data")
            roi_body = roi_data if isinstance(roi_data, Mapping) else projected
            roi_period = roi_body.get("period")
            period_info = roi_period if isinstance(roi_period, Mapping) else {}
            period_start = str(period_info.get("review_start") or "")
            period_end = str(period_info.get("review_end") or "")
            as_of = str(period_info.get("review_end") or "")
            walk_args["_roi_period"] = period_info
        if tool.startswith("expert_mcp_") and not period_start and not period_end and not as_of:
            period_start = self.default_period_start
            period_end = self.default_period_end
            as_of = self.default_as_of
        data_epoch = _find_metadata(
            projected, frozenset({"data_epoch", "epoch", "snapshot_hash", "sync_version"})
        )
        entity_dim, entity_key, entity_names = _scope_entity(args, projected)
        root = _WalkContext(
            entity_dim=entity_dim,
            entity_key=entity_key,
            entity_names=entity_names,
            period_start=period_start,
            period_end=period_end,
            as_of=as_of,
            allow_implicit=entity_key != "company",
        )
        before = len(self.entries)
        self._walk(
            projected,
            "$",
            root,
            tool=tool,
            args=walk_args,
            data_epoch=data_epoch,
            forced_domain=evidence_domain,
            in_list_row=False,
        )
        return len(self.entries) - before

    def _walk(
        self,
        node: Any,
        path: str,
        context: _WalkContext,
        *,
        tool: str,
        args: Mapping[str, Any],
        data_epoch: str,
        forced_domain: EvidenceDomain | None,
        in_list_row: bool,
    ) -> None:
        if isinstance(node, Mapping):
            if tool == "get_roi_analysis" and path in {
                "$.data.period",
                "$.data.scope",
                "$.period",
                "$.scope",
            }:
                return
            current = context
            if in_list_row:
                dim, key, names = _entity_from_row(node, path)
                if dim == "unknown":
                    current = _WalkContext("unknown", "", (), *context.period)
                else:
                    qualifiers: tuple[tuple[str, str], ...] = ()
                    if dim == "scenario" and node.get("target_gross_margin_pct") is not None:
                        qualifiers = (
                            ("target_gross_margin_pct", str(node["target_gross_margin_pct"])),
                        )
                    if dim == "week":
                        m_widx = re.search(r"\.weeks\[(\d+)\]$", path)
                        if m_widx:
                            w_ord = int(m_widx.group(1)) + 1
                            cn_ord = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六"}.get(
                                w_ord, ""
                            )
                            ord_aliases = [f"第{w_ord}周", f"第 {w_ord} 周"]
                            if cn_ord:
                                ord_aliases.extend([f"第{cn_ord}周"])
                            if w_ord == 1:
                                ord_aliases.extend(["首周", "头一周", "月初第一周"])
                            if node.get("_is_latest_week"):
                                ord_aliases.extend(
                                    ["最新一周", "最近一周", "最后一周", "本周", "当周"]
                                )
                            names = tuple(dict.fromkeys([*names, *ord_aliases]))
                    current = _WalkContext(dim, key, names, *context.period, qualifiers)
            if path.endswith(".latest_week_kpi") and node.get("week_label") not in (None, ""):
                wk_dim, wk_key, wk_names = _entity_from_row(node, path)
                if wk_dim == "week":
                    wk_names = tuple(
                        dict.fromkeys(
                            [*wk_names, "最新一周", "最近一周", "最后一周", "本周", "当周"]
                        )
                    )
                    wk_ctx = _WalkContext(
                        wk_dim,
                        wk_key,
                        wk_names,
                        *current.period,
                        current.qualifiers,
                        allow_implicit=True,
                    )
                    for raw_key, value in node.items():
                        self._walk(
                            value,
                            _path_key(path, str(raw_key)),
                            wk_ctx,
                            tool=tool,
                            args=args,
                            data_epoch=data_epoch,
                            forced_domain=forced_domain,
                            in_list_row=False,
                        )
            if path.endswith(".population_summary"):
                pop_dim = str(node.get("entity_dim") or args.get("entity_dim") or "").strip()
                if pop_dim:
                    current = _WalkContext(
                        current.entity_dim,
                        current.entity_key,
                        current.entity_names,
                        *current.period,
                        (*current.qualifiers, ("population_entity_dim", pop_dim)),
                        current.allow_implicit,
                    )
            if tool == "get_gross_margin_waterfall" and path.endswith(
                (".baseline_period", ".baseline")
            ):
                b_pair = args.get("_baseline_period")
                if isinstance(b_pair, tuple) and len(b_pair) == 2:
                    current = _WalkContext(
                        current.entity_dim,
                        current.entity_key,
                        current.entity_names,
                        str(b_pair[0]),
                        str(b_pair[1]),
                        current.as_of,
                        current.qualifiers,
                        current.allow_implicit,
                    )
            if tool == "compare_periods_or_entities":
                side = ""
                if path.startswith(("$.data.left_", "$.left_")):
                    side = "left"
                elif path.startswith(("$.data.right_", "$.right_")):
                    side = "right"
                if side:
                    baseline = side == "right"
                    node_start = str(node.get("period_start") or "")
                    node_end = str(node.get("period_end") or "")
                    start = (
                        str(args.get("baseline_start") or node_start or "")
                        if baseline
                        else (node_start or context.period_start)
                    )
                    end = (
                        str(args.get("baseline_end") or node_end or "")
                        if baseline
                        else (node_end or context.period_end)
                    )
                    if baseline and start and end:
                        self.baseline_periods.add((start, end))
                    dim, key, names = current.entity_dim, current.entity_key, current.entity_names
                    if str(args.get("mode") or "") not in {"period_mom", "period_custom"}:
                        key = str(args.get(side) or "")
                        dim = str(args.get("mode") or "entity")
                        names = (key,) if key else ()
                    current = _WalkContext(
                        dim, key, names, start, end, context.as_of, current.qualifiers
                    )
            for raw_key, value in node.items():
                key = str(raw_key)
                child_ctx = current
                if tool == "get_gross_margin_waterfall" and key.startswith("baseline_"):
                    b_pair = args.get("_baseline_period")
                    if isinstance(b_pair, tuple) and len(b_pair) == 2:
                        child_ctx = _WalkContext(
                            current.entity_dim,
                            current.entity_key,
                            current.entity_names,
                            str(b_pair[0]),
                            str(b_pair[1]),
                            current.as_of,
                            current.qualifiers,
                            current.allow_implicit,
                        )
                self._walk(
                    value,
                    _path_key(path, key),
                    child_ctx,
                    tool=tool,
                    args=args,
                    data_epoch=data_epoch,
                    forced_domain=forced_domain,
                    in_list_row=False,
                )
            return
        if isinstance(node, list):
            if (
                tool == "get_profit_and_loss_ranking"
                and path.endswith(".inversion_items")
                and ((context.period_start and context.period_end) or context.as_of)
            ):
                sku_rows: dict[str, list[Mapping[str, Any]]] = {}
                for item in node:
                    if isinstance(item, Mapping) and item.get("sku") not in (None, ""):
                        sku_rows.setdefault(str(item["sku"]), []).append(item)
                for _sku_key, rows_for_sku in sku_rows.items():
                    e_dim, e_key, e_names = _entity_from_row(rows_for_sku[0], f"{path}[0]")
                    if e_dim != "unknown":
                        cnt_val = Decimal(len(rows_for_sku))
                        cnt_path = f"{path}[sku={e_key}].inversion_doc_count"
                        cnt_entry = EvidenceEntry(
                            tenant_id=self.tenant_id,
                            role=self.role,
                            user_id=self.user_id,
                            period_start=context.period_start,
                            period_end=context.period_end,
                            as_of=context.as_of,
                            data_epoch=data_epoch,
                            entity_dim=e_dim,
                            entity_key=e_key,
                            entity_names=e_names,
                            metric_key="inversion_doc_count",
                            unit="count",
                            tool=tool,
                            json_path=cnt_path,
                            evidence_domain="ledger_fact",
                            value=cnt_val,
                            qualifiers=context.qualifiers,
                            allow_implicit=False,
                        )
                        cnt_dedupe = (
                            tool,
                            cnt_path,
                            "inversion_doc_count",
                            str(cnt_val),
                            context.period_start,
                            context.period_end,
                            context.as_of,
                            data_epoch,
                            e_dim,
                            e_key,
                            "count",
                            "ledger_fact",
                            context.qualifiers,
                        )
                        if cnt_dedupe not in self._entry_keys:
                            self._entry_keys.add(cnt_dedupe)
                            self.entries.append(cnt_entry)
            total_list_len = len(node)
            for index, value in enumerate(node):
                row_val = (
                    {**value, "_is_latest_week": True}
                    if total_list_len > 0
                    and index == total_list_len - 1
                    and path.endswith(".weeks")
                    and isinstance(value, Mapping)
                    else value
                )
                self._walk(
                    row_val,
                    f"{path}[{index}]",
                    context,
                    tool=tool,
                    args=args,
                    data_epoch=data_epoch,
                    forced_domain=forced_domain,
                    in_list_row=isinstance(row_val, Mapping),
                )
            return
        if isinstance(node, bool) or node is None or context.entity_dim == "unknown":
            return
        key = path.rsplit(".", 1)[-1].split("[", 1)[0]
        if not key or key in _NON_NUMERIC_KEYS or key == "_is_latest_week":
            return
        numeric_value: Decimal | None = None
        if isinstance(node, (int, float, Decimal)):
            try:
                numeric_value = Decimal(str(node))
            except InvalidOperation:
                return
        elif isinstance(node, str) and len(node) <= 240:
            if (
                tool == "get_gross_margin_waterfall"
                and ".disclosures[" in path
            ):
                b_pair = args.get("_baseline_period")
                b_ps = str(b_pair[0]) if isinstance(b_pair, tuple) and len(b_pair) == 2 else ""
                b_pe = str(b_pair[1]) if isinstance(b_pair, tuple) and len(b_pair) == 2 else ""
                wf_pairs: list[tuple[str, Decimal, str, str, str]] = []
                m_bucket = re.search(r"共\s*(\d+)\s*个有效成本桶", node)
                if m_bucket:
                    wf_pairs.append(
                        (
                            "valid_cost_bucket_count",
                            Decimal(m_bucket.group(1)),
                            "count",
                            context.period_start,
                            context.period_end,
                        )
                    )
                m_bl = re.search(r"基期\s*(\d+)\s*行", node)
                if m_bl and b_ps and b_pe:
                    wf_pairs.append(
                        (
                            "baseline_missing_cost_line_count",
                            Decimal(m_bl.group(1)),
                            "count",
                            b_ps,
                            b_pe,
                        )
                    )
                m_cl = re.search(r"本期\s*(\d+)\s*行", node)
                if m_cl:
                    wf_pairs.append(
                        (
                            "current_missing_cost_line_count",
                            Decimal(m_cl.group(1)),
                            "count",
                            context.period_start,
                            context.period_end,
                        )
                    )
                m_br = re.search(r"基期[^；]*?占比\s*(0\.\d+)", node)
                if m_br and b_ps and b_pe:
                    wf_pairs.append(
                        ("baseline_missing_cost_ratio", Decimal(m_br.group(1)), "ratio", b_ps, b_pe)
                    )
                m_cr = re.search(r"本期[^；]*?占比\s*(0\.\d+)", node)
                if m_cr:
                    wf_pairs.append(
                        (
                            "current_missing_cost_ratio",
                            Decimal(m_cr.group(1)),
                            "ratio",
                            context.period_start,
                            context.period_end,
                        )
                    )
                for m_key, m_val, m_unit, p_s, p_e in wf_pairs:
                    sub_path = f"{path}.{m_key}"
                    sub_entry = EvidenceEntry(
                        tenant_id=self.tenant_id,
                        role=self.role,
                        user_id=self.user_id,
                        period_start=p_s,
                        period_end=p_e,
                        as_of=context.as_of,
                        data_epoch=data_epoch,
                        entity_dim="company",
                        entity_key="company",
                        entity_names=(),
                        metric_key=m_key,
                        unit=m_unit,
                        tool=tool,
                        json_path=sub_path,
                        evidence_domain="ledger_fact",
                        value=m_val,
                        qualifiers=context.qualifiers,
                        allow_implicit=False,
                    )
                    sub_dedupe = (
                        tool,
                        sub_path,
                        m_key,
                        str(m_val),
                        p_s,
                        p_e,
                        context.as_of,
                        data_epoch,
                        "company",
                        "company",
                        m_unit,
                        "ledger_fact",
                        context.qualifiers,
                    )
                    if sub_dedupe not in self._entry_keys:
                        self._entry_keys.add(sub_dedupe)
                        self.entries.append(sub_entry)
                return
            if key in {"title", "detail"} and tool in {"get_company_overview", "get_today_actions"}:
                extracted_pairs: list[tuple[str, Decimal, str, str, str, tuple[str, ...]]] = []
                if tool == "get_company_overview" and ".alerts[" in path:
                    for rx, m_key in (
                        (r"沉默/流失预警终端\s*(\d+)\s*家", "silent_or_churn_count"),
                        (r"复购超期未订\s*(\d+)\s*组", "reorder_overdue_count"),
                        (r"样本不足降级\s*(\d+)\s*组", "insufficient_sample_count"),
                        (r"待核同单同品无行号记录\s*(\d+)\s*条", "ambiguous_sales_line_count"),
                    ):
                        m_al = re.search(rx, node)
                        if m_al:
                            extracted_pairs.append(
                                (m_key, Decimal(m_al.group(1)), "count", "company", "company", ())
                            )
                elif tool == "get_today_actions" and ".items[" in path:
                    m_th = re.search(r"预警线\s*[¥￥]?\s*([\d,]+(?:\.\d+)?)", node)
                    if m_th:
                        extracted_pairs.append(
                            (
                                "warning_threshold_yuan",
                                Decimal(m_th.group(1).replace(",", "")),
                                "yuan",
                                context.entity_dim,
                                context.entity_key,
                                context.entity_names,
                            )
                        )
                    m_ar = re.search(r"(\d+)\s*家门店有欠款", node)
                    if m_ar:
                        extracted_pairs.append(
                            (
                                "arrears_store_count",
                                Decimal(m_ar.group(1)),
                                "count",
                                context.entity_dim,
                                context.entity_key,
                                context.entity_names,
                            )
                        )
                for m_key, m_val, m_unit, e_dim, e_key, e_names in extracted_pairs:
                    sub_path = f"{path}.{m_key}"
                    domain = forced_domain or _domain_for_path(tool, sub_path, args)
                    if domain == "ledger_fact" and not (
                        (context.period_start and context.period_end) or context.as_of
                    ):
                        continue
                    sub_entry = EvidenceEntry(
                        tenant_id=self.tenant_id,
                        role=self.role,
                        user_id=self.user_id,
                        period_start=context.period_start,
                        period_end=context.period_end,
                        as_of=context.as_of,
                        data_epoch=data_epoch,
                        entity_dim=e_dim,
                        entity_key=e_key,
                        entity_names=e_names,
                        metric_key=m_key,
                        unit=m_unit,
                        tool=tool,
                        json_path=sub_path,
                        evidence_domain=domain,
                        value=m_val,
                        qualifiers=context.qualifiers,
                        allow_implicit=context.allow_implicit,
                    )
                    sub_dedupe = (
                        tool,
                        sub_path,
                        m_key,
                        str(m_val),
                        context.period_start,
                        context.period_end,
                        context.as_of,
                        data_epoch,
                        e_dim,
                        e_key,
                        m_unit,
                        domain,
                        context.qualifiers,
                    )
                    if sub_dedupe not in self._entry_keys:
                        self._entry_keys.add(sub_dedupe)
                        self.entries.append(sub_entry)
                return
            try:
                if key.endswith("_yuan"):
                    numeric_value = _money_value(node, key)
                elif len(node) <= 160 and _DECIMAL_RE.fullmatch(node.strip()):
                    numeric_value = Decimal(node.strip())
            except InvalidOperation:
                return
        if numeric_value is None or not numeric_value.is_finite():
            return
        if tool == "get_roi_analysis" and key == "investment_cents":
            period_info = args.get("_roi_period")
            roi_period = period_info if isinstance(period_info, Mapping) else {}
            context = _WalkContext(
                context.entity_dim,
                context.entity_key,
                context.entity_names,
                str(roi_period.get("campaign_start") or ""),
                str(roi_period.get("campaign_end") or ""),
                context.as_of,
                context.qualifiers,
                context.allow_implicit,
            )
        unit = _unit_for_key(key, node)
        domain = forced_domain or _domain_for_path(tool, path, args)
        if domain == "ledger_fact" and not (
            (context.period_start and context.period_end) or context.as_of
        ):
            return
        entry = EvidenceEntry(
            tenant_id=self.tenant_id,
            role=self.role,
            user_id=self.user_id,
            period_start=context.period_start,
            period_end=context.period_end,
            as_of=context.as_of,
            data_epoch=data_epoch,
            entity_dim=context.entity_dim,
            entity_key=context.entity_key,
            entity_names=context.entity_names,
            metric_key=key,
            unit=unit,
            tool=tool,
            json_path=path,
            evidence_domain=domain,
            value=numeric_value,
            qualifiers=context.qualifiers,
            allow_implicit=context.allow_implicit,
        )
        dedupe = (
            tool,
            path,
            key,
            str(numeric_value),
            context.period_start,
            context.period_end,
            context.as_of,
            data_epoch,
            context.entity_dim,
            context.entity_key,
            unit,
            domain,
            context.qualifiers,
        )
        if dedupe not in self._entry_keys:
            self._entry_keys.add(dedupe)
            self.entries.append(entry)

    def resolve_reference(
        self, ref: Mapping[str, Any]
    ) -> tuple[EvidenceEntry | None, EvidenceRejection]:
        tool = str(ref.get("tool") or "")
        json_path = str(ref.get("json_path") or "")
        metric_key = str(ref.get("metric_key") or "")
        candidates = [
            entry
            for entry in self.entries
            if entry.json_path == json_path and (not tool or entry.tool == tool)
        ]
        if not candidates:
            return None, EvidenceRejection("invalid_evidence_path", metric_key, json_path, "")
        checks = (
            ("tenant_id", "tenant_id", "cross_tenant"),
            ("role", "role", "cross_role"),
            ("user_id", "user_id", "cross_user"),
            ("period_start", "period_start", "cross_period"),
            ("period_end", "period_end", "cross_period"),
            ("as_of", "as_of", "cross_period"),
            ("data_epoch", "data_epoch", "cross_epoch"),
            ("entity_dim", "entity_dim", "cross_entity"),
            ("entity_key", "entity_key", "cross_entity"),
            ("metric_key", "metric_key", "cross_metric"),
            ("unit", "unit", "cross_unit"),
            ("evidence_domain", "evidence_domain", "cross_domain"),
        )
        for ref_key, entry_key, code in checks:
            expected = str(ref.get(ref_key) or "")
            if not expected:
                continue
            candidates = [
                entry for entry in candidates if str(getattr(entry, entry_key)) == expected
            ]
            if not candidates:
                return None, EvidenceRejection(code, metric_key, json_path, "")
        if len(candidates) != 1:
            return None, EvidenceRejection("ambiguous_evidence_ref", metric_key, json_path, "")
        return candidates[0], EvidenceRejection("", metric_key, json_path, "")

    @staticmethod
    def _previous_year(value: date) -> date:
        try:
            return value.replace(year=value.year - 1)
        except ValueError:
            return value.replace(year=value.year - 1, day=28)

    def _period_matches(
        self,
        entry: EvidenceEntry,
        context: str,
        token_offset: int = 0,
        sentence_prefix: str = "",
    ) -> bool:
        if entry.evidence_domain != "ledger_fact":
            return True
        period_seg = context
        seg_token_offset = token_offset
        colon_pos = max(context.rfind("：", 0, token_offset), context.rfind(":", 0, token_offset))
        if colon_pos > 0:
            hdr = context[:colon_pos]
            if _PERIOD_CURRENT_RE.search(hdr) or (
                self.default_period_start
                and len(self.default_period_start) >= 7
                and (
                    self.default_period_start[:7] in hdr
                    or re.search(rf"(?<!\d){int(self.default_period_start[5:7])}\s*月", hdr)
                )
            ):
                has_hdr_base = bool(
                    _PERIOD_BASELINE_RE.search(hdr)
                    or _PERIOD_PREVIOUS_MONTH_RE.search(hdr)
                    or _PERIOD_LAST_YEAR_RE.search(hdr)
                )
                if not has_hdr_base and len(self.baseline_periods) == 1:
                    b_s0, _ = next(iter(self.baseline_periods))
                    if len(b_s0) >= 7 and (
                        b_s0[:7] in hdr or re.search(rf"(?<!\d){int(b_s0[5:7])}\s*月", hdr)
                    ):
                        has_hdr_base = True
                if has_hdr_base:
                    period_seg = context[colon_pos + 1 :]
                    seg_token_offset = token_offset - (colon_pos + 1)
        split_left_of_transition = False
        if _PERIOD_TRANSITION_SPLIT_RE.search(period_seg):
            pos = 0
            raw_seg = period_seg
            for tr_match in _PERIOD_TRANSITION_SPLIT_RE.finditer(raw_seg):
                if seg_token_offset < tr_match.start():
                    period_seg = raw_seg[pos : tr_match.start()]
                    if pos == 0 and (
                        re.search(r"(?:由|从|自)\s*-?\d", period_seg)
                        or tr_match.group(0) in {"→", "->", "—>", "=>"}
                    ):
                        split_left_of_transition = True
                    break
                pos = tr_match.end()
            else:
                period_seg = raw_seg[pos:]

        def _detect_flags(seg: str) -> tuple[bool, bool, bool, bool]:
            c_flag = bool(_PERIOD_CURRENT_RE.search(seg))
            b_flag = bool(_PERIOD_BASELINE_RE.search(seg))
            pm_flag = bool(_PERIOD_PREVIOUS_MONTH_RE.search(seg))
            ly_flag = bool(_PERIOD_LAST_YEAR_RE.search(seg))
            if len(self.baseline_periods) == 1:
                b_s, _b_e = next(iter(self.baseline_periods))
                if len(b_s) >= 7:
                    b_ym = b_s[:7]
                    b_m = int(b_s[5:7])
                    if b_ym in seg or re.search(rf"(?<!\d){b_m}\s*月", seg):
                        b_flag = True
                        if not _PERIOD_CURRENT_RE.search(seg):
                            c_flag = False
            if self.default_period_start and len(self.default_period_start) >= 7:
                c_ym = self.default_period_start[:7]
                c_m = int(self.default_period_start[5:7])
                if c_ym in seg or re.search(rf"(?<!\d){c_m}\s*月", seg):
                    c_flag = True
            return c_flag, b_flag, pm_flag, ly_flag

        current, baseline, previous_month, last_year = _detect_flags(period_seg)
        if (
            split_left_of_transition
            and not any((current, baseline, previous_month, last_year))
            and len(self.baseline_periods) == 1
        ):
            baseline = True
        if (
            not any((current, baseline, previous_month, last_year))
            and sentence_prefix
            and not re.search(r"环比|同比|差额|差值|增减|变化|变动|较上|比上", period_seg)
        ):
            prior_clauses = [
                cl for cl in _CLAUSE_BREAK_RE.split(sentence_prefix) if cl.strip()
            ]
            if prior_clauses:
                p_cur, p_base, p_pm, p_ly = _detect_flags(prior_clauses[-1])
                if not p_cur and any((p_base, p_pm, p_ly)):
                    current, baseline, previous_month, last_year = (
                        p_cur,
                        p_base,
                        p_pm,
                        p_ly,
                    )

        prev_equals_baseline = False
        if (
            baseline
            and previous_month
            and len(self.baseline_periods) == 1
            and self.default_period_start
            and not re.search(
                r"(?:上月|基期)\s*(?:与|和|及|跟|或)\s*(?:上月|基期)",
                period_seg,
            )
        ):
            try:
                cur_s = date.fromisoformat(self.default_period_start)
                prev_e = cur_s.isoformat()
                prev_s = (cur_s.replace(day=1) - timedelta(days=1)).replace(day=1).isoformat()
                if (prev_s, prev_e) == next(iter(self.baseline_periods)):
                    prev_equals_baseline = True
            except ValueError:
                pass
        if prev_equals_baseline:
            previous_month = False
        if sum((current, baseline, previous_month, last_year)) > 1:
            return False
        if entry.tool == "get_roi_analysis" and not any(
            (current, baseline, previous_month, last_year)
        ):
            return True
        if not any(self.default_period):
            return not (current or baseline or previous_month or last_year)
        expected_start = self.default_period_start
        expected_end = self.default_period_end
        try:
            if previous_month and self.default_period_start:
                current_start = date.fromisoformat(self.default_period_start)
                expected_end = current_start.isoformat()
                expected_start = (
                    (current_start.replace(day=1) - timedelta(days=1)).replace(day=1)
                ).isoformat()
            elif last_year and self.default_period_start and self.default_period_end:
                expected_start = self._previous_year(
                    date.fromisoformat(self.default_period_start)
                ).isoformat()
                expected_end = self._previous_year(
                    date.fromisoformat(self.default_period_end)
                ).isoformat()
        except ValueError:
            return False
        if baseline:
            if len(self.baseline_periods) != 1:
                return False
            expected_start, expected_end = next(iter(self.baseline_periods))
        if not entry.period_start and not entry.period_end:
            return not (baseline or previous_month or last_year) and bool(
                entry.as_of and entry.as_of == self.default_as_of
            )
        if baseline or previous_month or last_year:
            return (entry.period_start, entry.period_end) == (expected_start, expected_end) and (
                not self.default_as_of
                or not entry.as_of
                or entry.as_of <= self.default_as_of
            )
        if not self.default_period_start and not self.default_period_end and self.default_as_of:
            return not entry.as_of or entry.as_of == self.default_as_of
        if not self.default_as_of:
            return (entry.period_start, entry.period_end) == (expected_start, expected_end)
        return entry.period == (expected_start, expected_end, self.default_as_of)

    def _scenario_frequencies(self, context: str) -> set[str]:
        frequencies: set[str] = set()
        for candidate in self.entries:
            if candidate.entity_dim != "scenario":
                continue
            if any(name and name in context for name in candidate.entity_names):
                frequencies.add(candidate.entity_key)
        return frequencies

    @staticmethod
    def _scenario_targets(context: str) -> set[Decimal]:
        return {
            Decimal(match.group(1))
            for match in re.finditer(r"目标毛利率\s*(-?\d+(?:\.\d+)?)\s*[%％]", context)
        }

    def _scenario_entity_matches(
        self, entry: EvidenceEntry, clause_context: str, sentence_prefix: str
    ) -> bool:
        frequencies = self._scenario_frequencies(clause_context)
        if len(frequencies) > 1:
            return False
        if not frequencies:
            frequencies = self._scenario_frequencies(sentence_prefix)
            if len(frequencies) != 1:
                return False
        if entry.entity_key not in frequencies:
            return False
        targets = self._scenario_targets(clause_context)
        if len(targets) > 1:
            return False
        target_dependent = entry.metric_key in {
            "breakeven_monthly_sales_yuan",
            "store_monthly_breakeven_sales_yuan",
            "target_gross_margin_pct",
        }
        if not targets and target_dependent:
            targets = self._scenario_targets(sentence_prefix)
            if len(targets) != 1:
                return False
        if targets:
            declared = dict(entry.qualifiers).get("target_gross_margin_pct")
            if declared is None:
                return not target_dependent
            if Decimal(declared) not in targets:
                return False
        return True

    @staticmethod
    def _company_entity_matches(context: str) -> bool:
        if _NAMED_OBJECT_RE.search(context):
            return False
        if re.search(
            r"(?:(?:该|这|此|那|某|单个|单一|头号|榜首|第一大)(?:家|款|个|位)?|"
            r"(?<![开下退掉有零免补首大])单(?:家|款|个))"
            r"(?:门店|客户|商品|单品|产品|区域|仓库|业务员|品牌|终端|供应商|[Ss][Kk][Uu])",
            context,
        ) and not _COMPANY_SCOPE_RE.search(context):
            return False
        return not bool(
            re.search(
                r"(?:门店|客户|商品|单品|产品|区域|仓库|业务员|品牌|终端|供应商)"
                r"\s*[「『“\"][^」』”\"]{2,24}[」』”\"]|"
                r"[\u4e00-\u9fff]{2,12}"
                r"(?:超市|便利店|商店|商行|副食|百货|旗舰店|专卖店|小卖部|批发部)",
                context,
            )
        )

    @staticmethod
    def _population_dim_matches(entry: EvidenceEntry, context: str) -> bool:
        pop_dim = dict(entry.qualifiers).get("population_entity_dim", "")
        if not pop_dim:
            return True
        if pop_dim in {"sku", "product"}:
            return not (
                re.search(r"门店|客户|终端|区域|片区", context)
                and not re.search(r"商品|单品|产品|品项|[Ss][Kk][Uu]", context)
            )
        if pop_dim == "store":
            return not (
                re.search(r"商品|单品|产品|品项|[Ss][Kk][Uu]|区域|片区", context)
                and not re.search(r"门店|终端", context)
            )
        if pop_dim == "customer_all":
            return not (
                re.search(r"商品|单品|产品|品项|[Ss][Kk][Uu]|区域|片区", context)
                and not re.search(r"客户|门店|终端", context)
            )
        if pop_dim == "region":
            return not (
                re.search(r"门店|客户|终端|商品|单品|产品|品项|[Ss][Kk][Uu]", context)
                and not re.search(r"区域|片区", context)
            )
        return True

    def _entity_matches(
        self,
        entry: EvidenceEntry,
        context: str,
        token_start: int,
        candidate_entries: list[EvidenceEntry],
        sentence_prefix: str = "",
        line_prefix_before_sent: str = "",
        prior_discourse: str = "",
        parent_entity_context: str = "",
        present_name_sets: tuple[
            tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]
        ]
        | None = None,
    ) -> bool:
        # 屏蔽不包含当前数字的独立括号补充说明（如“调出这 4 张退货原单（最高单品是王老吉...）”），
        # 但绝不破坏商品全称自身的规格括号（如“王老吉(20*310mL铝罐)”）。
        if present_name_sets is None:
            all_names_w: list[str] = []
            all_names_nw: list[str] = []
            pref_names_w: list[str] = []
            pref_names_nw: list[str] = []
            for cand in candidate_entries:
                is_wk = cand.entity_dim == "week"
                is_non_ent = cand.entity_dim in {"company", "scenario", "unknown"} or (
                    cand.entity_key in {"company", "__all__", "*"}
                )
                for nm in cand.entity_names:
                    if not nm or len(nm) < 2:
                        continue
                    all_names_w.append(nm)
                    if not is_wk:
                        all_names_nw.append(nm)
                    if not is_non_ent:
                        pref_names_w.append(nm)
                        if not is_wk:
                            pref_names_nw.append(nm)
            present_name_sets = (
                tuple(dict.fromkeys(all_names_nw)),
                tuple(dict.fromkeys(all_names_w)),
                tuple(dict.fromkeys(pref_names_nw)),
                tuple(dict.fromkeys(pref_names_w)),
            )
        all_names_any = present_name_sets[1]
        active_names = present_name_sets[1] if entry.entity_dim == "week" else present_name_sets[0]
        prefix_names = present_name_sets[3] if entry.entity_dim == "week" else present_name_sets[2]
        entry_name_set = set(entry.entity_names)
        context_lower = context.lower()

        scan_context = context
        for paren_re in _ENTITY_PAREN_RES:
            for pm in paren_re.finditer(scan_context):
                if pm.start() <= token_start:
                    continue
                is_part_of_entity = any(
                    (pos := _fast_find_entity_pos(context, context_lower, name)) >= 0
                    and pos < pm.start()
                    and pos + len(name) >= min(pm.end(), len(context))
                    for name in all_names_any
                )
                if not is_part_of_entity:
                    scan_context = (
                        scan_context[: pm.start()]
                        + (" " * (pm.end() - pm.start()))
                        + scan_context[pm.end() :]
                    )
        scan_lower = scan_context.lower()

        mentions: list[tuple[int, str]] = []
        for name in active_names:
            pos = _fast_find_entity_pos(scan_context, scan_lower, name)
            if pos >= 0:
                mentions.append((abs(pos - token_start), name))
        if mentions:
            mentioned_names = {name for _d, name in mentions}
            if "分别" in scan_context or "分别" in sentence_prefix:
                enum_prefix = re.split(
                    r"[。；;！!\n，]|(?<!\d),|,(?!\d{3})", sentence_prefix
                )[-1]
                enum_lower = enum_prefix.lower()
                for name in active_names:
                    if _fast_find_entity_pos(enum_prefix, enum_lower, name) >= 0:
                        mentioned_names.add(name)
                if len(mentioned_names) >= 2:
                    return bool(entry_name_set & mentioned_names)
            if len(mentioned_names) >= 2:
                before_spans = [
                    (pos, pos + len(name), name)
                    for name in mentioned_names
                    if 0
                    <= (pos := _fast_find_entity_pos(scan_context, scan_lower, name))
                    < token_start
                ]
                if len(before_spans) >= 2:
                    first_end = min(e for _s, e, _n in before_spans)
                    last_start = max(s for s, _e, _n in before_spans)
                    between = scan_context[first_end:last_start] if last_start >= first_end else ""
                    if "分别" in scan_context or (
                        last_start >= first_end
                        and not re.search(r"\d", between)
                        and re.search(r"与|和|及", between)
                    ):
                        return bool(entry_name_set & mentioned_names)
            nearest = min(distance for distance, _name in mentions)
            nearest_names = {name for distance, name in mentions if distance == nearest}
            return bool(entry_name_set & nearest_names)
        if entry.entity_key in {"company", "__all__", "*"} or entry.entity_dim == "company":
            return self._company_entity_matches(scan_context)
        if _NAMED_OBJECT_RE.search(scan_context):
            return False
        if (
            entry.entity_dim not in {"company", "scenario", "unknown"}
            and not _COMPANY_SCOPE_RE.search(scan_context)
            and not re.search(r"合计|总计|总体|整体|平均|均值", scan_context)
            and (
                _RANKING_BOUND_CLAUSE_RE.search(scan_context)
                or _RANKING_BOUND_CLAUSE_RE.search(sentence_prefix[-64:])
            )
        ):
            return True
        scan_without_anaphora = _ANAPHORIC_OBJECT_RE.sub("", scan_context)
        if _canonical_metric(entry.metric_key).endswith("share"):
            scan_without_anaphora = re.sub(
                r"占(?:全公司|本公司|我司|公司整体|公司|全部|总|整体|商品|单品|客户|门店|终端)*"
                r"(?:退货|销退|销售|净销|毛利|应收|欠款|总额|金额)+",
                "占比",
                scan_without_anaphora,
            )
        rank_path_match = _RANK_INDEX_PATH_RE.search(entry.json_path)
        if rank_path_match:
            entry_rank_idx = int(rank_path_match.group(1))
            rank_ref = ""
            clause_ranks = _extract_rank_indices(scan_context)
            if entry_rank_idx in clause_ranks:
                rank_ref = scan_context
            elif (
                not clause_ranks
                and not _OBJECT_EXPRESSION_RE.search(scan_without_anaphora)
                and entry_rank_idx in _extract_rank_indices(sentence_prefix)
            ):
                rank_ref = sentence_prefix
            if rank_ref:
                dim_conflict = (
                    entry.entity_dim in {"store", "customer"}
                    and bool(re.search(r"商品|单品|产品|品项|[Ss][Kk][Uu]", rank_ref))
                    and not bool(re.search(r"门店|客户|终端", rank_ref))
                ) or (
                    entry.entity_dim == "product"
                    and bool(re.search(r"门店|客户|终端", rank_ref))
                    and not bool(re.search(r"商品|单品|产品|品项|[Ss][Kk][Uu]", rank_ref))
                )
                if not dim_conflict:
                    return True
        has_other_object = bool(_OBJECT_EXPRESSION_RE.search(scan_without_anaphora))
        same_dim_generic_only = False
        if has_other_object and not _COMPANY_SCOPE_RE.search(scan_without_anaphora):
            dim_noun_re = {
                "store": r"门店|终端",
                "customer": r"客户|门店",
                "product": r"商品|单品|产品|[Ss][Kk][Uu]",
                "region": r"区域",
                "sales_rep": r"业务员",
                "warehouse": r"仓库",
                "brand": r"品牌",
            }.get(entry.entity_dim)
            if dim_noun_re:
                stripped_same_dim = re.sub(dim_noun_re, "", scan_without_anaphora)
                same_dim_generic_only = not bool(_OBJECT_EXPRESSION_RE.search(stripped_same_dim))
        if has_other_object and not same_dim_generic_only:
            return False

        def _match_from_prefix(pref: str) -> bool | None:
            if not pref or entry.entity_dim in {"scenario", "unknown"}:
                return None
            prefix_clauses = [
                c
                for c in re.split(
                    r"[。；;！!\n，、]|\s+/\s+|(?<!\d),|,(?!\d{3})|[）)]\s*(?:与|和|及|以及)\s*",
                    pref,
                )
                if c.strip()
            ]
            for p_clause in reversed(prefix_clauses):
                p_clean = re.sub(
                    r"占(?:全公司|本公司|我司|公司整体|公司|全部|总|整体)"
                    r"(?:退货|销退|销售|净销|毛利|应收|欠款|总额|金额)*",
                    "占比",
                    p_clause,
                )
                p_clean_lower = p_clean.lower()
                prefix_spans: list[tuple[int, int, str]] = []
                for name in prefix_names:
                    pos = _fast_find_entity_pos(p_clean, p_clean_lower, name, last=True)
                    if pos >= 0:
                        prefix_spans.append((pos, pos + len(name), name))
                if not prefix_spans:
                    if _COMPANY_SCOPE_RE.search(p_clean):
                        return False
                    continue
                last_end = max(end_pos for _s, end_pos, _n in prefix_spans)
                if _COMPANY_SCOPE_RE.search(p_clean[last_end:]):
                    return False
                maximal_names = {
                    name
                    for s1, e1, name in prefix_spans
                    if not any(
                        s2 <= s1 and e2 >= e1 and (s2, e2) != (s1, e1)
                        for s2, e2, _other in prefix_spans
                    )
                }
                if (
                    "分别" in scan_context
                    or "分别" in sentence_prefix
                    or re.search(r"与|和|及", p_clean)
                ):
                    return bool(
                        maximal_names and any(n in maximal_names for n in entry.entity_names)
                    )
                return bool(maximal_names and maximal_names <= set(entry.entity_names))
            return None

        sent_res = _match_from_prefix(sentence_prefix)
        if sent_res is not None:
            if sent_res:
                return True
        else:
            matched_line = False
            if line_prefix_before_sent:
                line_res = _match_from_prefix(line_prefix_before_sent)
                if line_res:
                    return True
                matched_line = line_res is not None
            if not matched_line and parent_entity_context:
                parent_res = _match_from_prefix(parent_entity_context)
                if parent_res:
                    return True
        if has_other_object and not same_dim_generic_only:
            return False
        if (
            prior_discourse
            and entry.entity_dim not in {"company", "scenario", "unknown"}
            and not _COMPANY_SCOPE_RE.search(scan_context)
            and re.search(r"(?:这|该|此|其(?!中|余|他|它|次)|上述|前述|以上)", scan_context)
            and any(
                name
                and len(name) >= 2
                and _fast_find_entity_pos(prior_discourse, prior_discourse.lower(), name) >= 0
                for name in entry.entity_names
            )
        ):
            return True
        if has_other_object:
            return False
        if not entry.allow_implicit:
            return False
        canonical = _canonical_metric(entry.metric_key)
        same_metric_entities = {
            (candidate.entity_dim, candidate.entity_key)
            for candidate in candidate_entries
            if _canonical_metric(candidate.metric_key) == canonical
            and candidate.entity_dim not in {"scenario", "unknown"}
        }
        return same_metric_entities == {(entry.entity_dim, entry.entity_key)}

    @staticmethod
    def _domain_matches(
        entry: EvidenceEntry,
        context: str,
        token_offset: int = 0,
        sentence_prefix: str = "",
        list_header_context: str = "",
    ) -> bool:
        clean_ctx = context
        scoped_to_paren = False
        for inner_re in _DOMAIN_INNER_PAREN_RES:
            for pm in inner_re.finditer(context):
                if pm.start() <= token_offset < pm.end():
                    inner_txt = pm.group(1)
                    if (
                        _KNOWLEDGE_RE.search(inner_txt)
                        or _BENCHMARK_NOUN_RE.search(inner_txt)
                        or _SCENARIO_RE.search(inner_txt)
                        or _HYPOTHESIS_RE.search(inner_txt)
                        or _COMPANY_FACT_RE.search(inner_txt)
                    ):
                        clean_ctx = inner_txt
                        token_offset = max(0, token_offset - (pm.start() + 1))
                        scoped_to_paren = True
                    break
            if scoped_to_paren:
                break
        if not scoped_to_paren:
            for paren_re in _DOMAIN_BLANK_PAREN_RES:
                for pm in paren_re.finditer(clean_ctx):
                    if pm.start() <= token_offset < pm.end():
                        continue
                    span_len = pm.end() - pm.start()
                    if (
                        span_len >= 8
                        or _KNOWLEDGE_RE.search(pm.group(0))
                        or _BENCHMARK_NOUN_RE.search(pm.group(0))
                        or _SCENARIO_RE.search(pm.group(0))
                    ):
                        clean_ctx = (
                            clean_ctx[: pm.start()]
                            + (" " * span_len)
                            + clean_ctx[pm.end() :]
                        )
        segment = clean_ctx
        seg_start = 0
        if _COMPARISON_SPLIT_RE.search(clean_ctx):
            pos = 0
            for comp_match in _COMPARISON_SPLIT_RE.finditer(clean_ctx):
                if token_offset < comp_match.start():
                    segment = clean_ctx[pos : comp_match.start()]
                    seg_start = pos
                    break
                pos = comp_match.end()
            else:
                segment = clean_ctx[pos:]
                seg_start = pos
        seg_company = bool(_COMPANY_FACT_RE.search(segment))
        knowledge = bool(_KNOWLEDGE_RE.search(segment))
        scenario = bool(_SCENARIO_RE.search(segment))
        scenario_claim = bool(_SCENARIO_CLAIM_RE.search(segment))
        hypothesis = bool(_HYPOTHESIS_RE.search(segment))
        if entry.evidence_domain == "ledger_fact":
            if scenario_claim:
                return False
            seg_offset = max(0, token_offset - seg_start)
            bench_matches = list(_BENCHMARK_NOUN_RE.finditer(segment))
            benchmark_only = any(bm.start() <= seg_offset for bm in bench_matches)
            ledger_cue = (
                seg_company
                or bool(_PERIOD_CURRENT_RE.search(segment))
                or bool(re.search(r"高达|已达|飙升至|账面", segment))
            )
            return not (benchmark_only and not ledger_cue)
        if seg_company:
            return False
        if entry.evidence_domain == "derived_scenario":
            return scenario and not hypothesis
        if entry.evidence_domain == "knowledge_reference":
            inherited_knowledge = (
                bool(_KNOWLEDGE_RE.search(sentence_prefix))
                and not bool(_COMPANY_FACT_RE.search(sentence_prefix))
            ) or (
                bool(_KNOWLEDGE_RE.search(list_header_context))
                and not bool(_COMPANY_FACT_RE.search(list_header_context))
            )
            return (knowledge or inherited_knowledge or hypothesis) and not scenario
        if entry.evidence_domain == "hypothesis":
            return hypothesis and not knowledge and not scenario
        return False

    @staticmethod
    def _metric_distance(
        entry: EvidenceEntry,
        clause_context: str,
        clause_token_start: int,
        prior_sentence_context: str = "",
        list_header_context: str = "",
    ) -> tuple[int, int] | None:
        token_match = re.match(r"\d[\d,]*(?:\.\d+)?", clause_context[clause_token_start:])
        token_end = clause_token_start + (token_match.end() if token_match else 0)
        canonical = _canonical_metric(entry.metric_key)
        if (
            canonical
            in {
                "return_doc_count",
                "confirmed_returns",
            }
            and token_match
            and (
                re.search(r"退货|销退|冲退", clause_context)
                or re.search(r"退货|销退|冲退", prior_sentence_context)
            )
        ):
            tail = clause_context[token_end:].lstrip("*_` ")
            if tail.startswith(("单", "笔", "张")) and not re.search(
                r"订单|销售单|采购单|回款|收款", clause_context
            ):
                return (2, -2)
        if (
            canonical
            in {
                "order_count",
                "valid_order_count",
                "confirmed_orders",
            }
            and token_match
            and not re.search(r"退货|销退|冲退|红冲|冲红|采购|回款|收款", clause_context)
        ):
            tail = clause_context[token_end:].lstrip("*_` ")
            if tail.startswith(("单", "笔")):
                return (2, -2)
        if (
            canonical == "return_line_count"
            and token_match
            and re.search(r"退货|销退|冲退", clause_context)
        ):
            tail = clause_context[token_end:].lstrip("*_` ")
            if tail.startswith(("行", "笔", "条")):
                return (2, -2)
        aliases = _aliases_for_entry(entry)
        penalize_uncertain_profit = bool(
            canonical == "profitable_count"
            and re.search(r"待核|未核|缺成本|未覆盖|未全覆盖|无法|暂未|不能|未判定", clause_context)
        )
        best: tuple[int, int] | None = None
        for alias in aliases:
            if alias == "占" and entry.unit != "percent":
                continue
            for match in re.finditer(re.escape(alias), clause_context):
                max_gap = 72
                if match.end() <= clause_token_start:
                    between_before = clause_context[match.end() : clause_token_start]
                    has_earlier_distinct_num = bool(
                        re.search(r"\d", between_before)
                        and not re.fullmatch(
                            r"\s*-?\d[\d,]*(?:\.\d+)?\s*(?:万元|亿元|万|亿|元|[%％]|倍)?\s*"
                            r"(?:[（(]|/|至|到|[~～–—-])\s*-?",
                            between_before,
                        )
                    )
                    has_subset_transition = bool(
                        re.search(r"中有|里有|之中|其中|里面有|内有", between_before)
                    )
                    if has_earlier_distinct_num:
                        max_gap = 116
                    gap = (clause_token_start - match.end()) + (
                        36 if has_earlier_distinct_num else (28 if has_subset_transition else 0)
                    )
                elif match.start() >= token_end:
                    between_after = clause_context[token_end : match.start()]
                    is_prenominal_head = bool(
                        re.fullmatch(
                            r"\s*[*_` ]*(?:万元|亿元|万|亿|元|块|[%％]|倍)?"
                            r"(?:\s*[（(]\s*-?\d[\d,]*(?:\.\d+)?\s*(?:元|万元|亿元|[%％])\s*[）)])?"
                            r"\s*[）)]?\s*的\s*",
                            between_after,
                        )
                    )
                    if is_prenominal_head:
                        gap = 2
                    else:
                        closed_unit_or_next_clause = bool(
                            re.search(r"[（(]|而|但|且|却|其中|对比", between_after)
                            or re.match(
                                r"^\s*[*_` ]*(?:万元|亿元|万|亿|元|块|[%％]|倍)",
                                between_after,
                            )
                        )
                        gap = (match.start() - token_end) + (
                            28 if closed_unit_or_next_clause else 0
                        )
                else:
                    gap = 0
                if penalize_uncertain_profit:
                    gap += 40
                if gap > max_gap:
                    continue
                score = (gap, -len(alias))
                if best is None or score < best:
                    best = score
        if best is None and prior_sentence_context:
            for alias in aliases:
                if alias == "占":
                    continue
                pos = prior_sentence_context.rfind(alias)
                if pos >= 0:
                    gap = 120 + (len(prior_sentence_context) - (pos + len(alias)))
                    if gap <= 280:
                        score = (gap, -len(alias))
                        if best is None or score < best:
                            best = score
        if best is None and list_header_context:
            for alias in aliases:
                if alias == "占":
                    continue
                pos = list_header_context.rfind(alias)
                if pos >= 0:
                    gap = 290 + (len(list_header_context) - (pos + len(alias)))
                    score = (gap, -len(alias))
                    if best is None or score < best:
                        best = score
        return best

    @staticmethod
    def _token_unit(masked: str, start: int, end: int) -> str:
        before = masked[max(0, start - 6) : start].rstrip("*_` ")
        after = masked[end : end + 20].lstrip("*_` ")
        if re.match(r"^[~～–—-]\s*\d+(?:\.\d+)?\s*[%％]", after):
            return "percent"
        if re.match(r"^[~～–—-]\s*\d+(?:\.\d+)?\s*倍", after) or after.startswith("倍"):
            return "ratio"
        if after.startswith(("%", "％", "个百分点", "个点")):
            return "percent"
        if after.startswith(("万元", "万")):
            return "wan_yuan"
        if after.startswith(("亿元", "亿")):
            return "yi_yuan"
        if after.startswith(("元", "块")) or before.endswith(("¥", "￥", "$")):
            return "yuan"
        if after.startswith("分") and not after.startswith("分钟"):
            return "cents"
        if after.startswith("行") or re.match(r"^/\s*\d[\d,]*\s*行", after):
            return "row"
        if after.startswith(
            (
                "单",
                "家",
                "个",
                "款",
                "批",
                "件",
                "盒",
                "箱",
                "次",
                "张",
                "条",
                "项",
                "店",
                "品",
                "户",
                "人",
                "组",
                "周",
                "天",
                "日",
                "笔",
                "罐",
                "瓶",
                "支",
                "袋",
                "片",
                "听",
                "包",
                "桶",
                "提",
            )
        ):
            return "count"
        return "number"

    @staticmethod
    def _value_in_unit(entry: EvidenceEntry, token_unit: str) -> Decimal | None:
        value = entry.value
        if token_unit in {"yuan", "wan_yuan", "yi_yuan", "cents"}:
            if entry.unit not in {"yuan", "cents"}:
                return None
            yuan = value / Decimal(100) if entry.unit == "cents" else value
            if token_unit == "cents":
                return yuan * 100
            if token_unit == "wan_yuan":
                return yuan / Decimal(10_000)
            if token_unit == "yi_yuan":
                return yuan / Decimal(100_000_000)
            return yuan
        if token_unit == "percent":
            if entry.unit == "percent":
                return value
            if entry.unit in {"ratio", "fraction"}:
                return value * 100
            return None
        if token_unit in {"ratio", "fraction"}:
            if entry.unit not in {"ratio", "fraction"}:
                return None
            return value
        if token_unit == "number" and entry.unit in {"count", "row", "ratio"}:
            return value
        if token_unit == "count" and entry.unit == "number":
            return value
        if {token_unit, entry.unit} == {"count", "row"} and (
            "line" in entry.metric_key or "row" in entry.metric_key
        ):
            return value
        if token_unit != entry.unit:
            return None
        return value

    def match_token_entries(
        self,
        source: str,
        masked: str,
        start: int,
        end: int,
        token: Decimal,
        *,
        negative: bool | None,
        allowed_entries: frozenset[EvidenceEntry] | None = None,
        default_list_header: str = "",
    ) -> list[EvidenceEntry]:
        sent_left = 0
        for s_match in _SENTENCE_BREAK_RE.finditer(source, 0, start):
            sent_left = s_match.end()
        sent_right_match = _SENTENCE_BREAK_RE.search(source, end)
        sent_right = sent_right_match.start() if sent_right_match else len(source)
        line_prefix = source[sent_left:sent_right].lstrip()
        list_header_context = default_list_header
        if sent_left > 0 and re.match(r"^(?:[-*•·]|\d{1,2}[.、)）])\s*", line_prefix):
            prior_lines = [
                ln.strip()
                for ln in source[max(0, sent_left - 2400) : sent_left].splitlines()
                if ln.strip()
            ]
            for prev_ln in reversed(prior_lines):
                if not re.match(r"^(?:[-*•·]|\d{1,2}[.、)）])\s*", prev_ln):
                    list_header_context = prev_ln[-160:]
                    break
        clause_context, clause_start = _clause_context(source, start, end)
        sentence_prefix = _sentence_prefix(source, start)
        line_left = source.rfind("\n", 0, start) + 1
        line_prefix_before_sent = source[line_left:sent_left] if sent_left > line_left else ""
        clause_abs_left = start - clause_start
        prior_clauses_in_sent = (
            source[sent_left:clause_abs_left] if clause_abs_left > sent_left else ""
        )
        prior_sentence_context = prior_clauses_in_sent[-160:]
        token_unit = self._token_unit(masked, start, end)
        candidates: list[tuple[tuple[int, int], EvidenceEntry, Decimal]] = []
        candidate_entries = (
            list(self.entries)
            if allowed_entries is None
            else [entry for entry in self.entries if entry in allowed_entries]
        )
        source_lower = source.lower()
        all_names_w_list: list[str] = []
        all_names_nw_list: list[str] = []
        pref_names_w_list: list[str] = []
        pref_names_nw_list: list[str] = []
        seen_w: set[str] = set()
        seen_nw: set[str] = set()
        seen_pw: set[str] = set()
        seen_pnw: set[str] = set()
        for cand in candidate_entries:
            is_wk = cand.entity_dim == "week"
            is_non_ent = cand.entity_dim in {"company", "scenario", "unknown"} or (
                cand.entity_key in {"company", "__all__", "*"}
            )
            for nm in cand.entity_names:
                if not nm or len(nm) < 2 or nm.lower() not in source_lower:
                    continue
                if nm not in seen_w:
                    seen_w.add(nm)
                    all_names_w_list.append(nm)
                if not is_wk and nm not in seen_nw:
                    seen_nw.add(nm)
                    all_names_nw_list.append(nm)
                if not is_non_ent:
                    if nm not in seen_pw:
                        seen_pw.add(nm)
                        pref_names_w_list.append(nm)
                    if not is_wk and nm not in seen_pnw:
                        seen_pnw.add(nm)
                        pref_names_nw_list.append(nm)
        present_name_sets = (
            tuple(all_names_nw_list),
            tuple(all_names_w_list),
            tuple(pref_names_nw_list),
            tuple(pref_names_w_list),
        )
        parent_entity_context = ""
        if line_left > 0:
            cur_raw_line = source[line_left:sent_right]
            cur_indent = len(cur_raw_line) - len(cur_raw_line.lstrip())
            cur_stripped = cur_raw_line.lstrip()
            raw_prior_lines = [
                ln
                for ln in source[max(0, line_left - 1800) : line_left].splitlines()
                if ln.strip()
            ]
            if cur_indent >= 2 and re.match(r"^(?:[-*•·]|\d{1,2}[.、)）])\s*", cur_stripped):
                for prev_raw in reversed(raw_prior_lines):
                    prev_indent = len(prev_raw) - len(prev_raw.lstrip())
                    if prev_indent < cur_indent:
                        parent_entity_context = prev_raw.strip()[-160:]
                        break
            elif re.match(r"^[-*•·]\s*", cur_stripped):
                intervening: list[str] = []
                header_candidate = ""
                for prev_raw in reversed(raw_prior_lines):
                    p_strip = prev_raw.lstrip()
                    if re.match(r"^[-*•·]\s*", p_strip):
                        intervening.append(p_strip)
                    else:
                        if p_strip.endswith(("：", ":")) or re.match(
                            r"^(?:#{1,6}\s+|\d{1,2}[.、)）]\s+|\*\*)", p_strip
                        ):
                            header_candidate = p_strip[-160:]
                        break
                if header_candidate:
                    intervening_lower = "\n".join(intervening).lower()
                    sibling_has_entity = bool(intervening) and any(
                        not nm.isdigit() and nm.lower() in intervening_lower
                        for nm in present_name_sets[3]
                    )
                    if not sibling_has_entity:
                        parent_entity_context = header_candidate
        for entry in candidate_entries:
            if negative is True and entry.value >= 0:
                continue
            if negative is False and entry.value < 0:
                continue
            if not self._period_matches(
                entry, clause_context, clause_start, prior_clauses_in_sent
            ):
                continue
            if not self._population_dim_matches(entry, clause_context):
                continue
            if entry.entity_dim == "scenario":
                if not self._scenario_entity_matches(entry, clause_context, sentence_prefix):
                    continue
            elif not self._entity_matches(
                entry,
                clause_context,
                clause_start,
                candidate_entries,
                sentence_prefix,
                line_prefix_before_sent,
                source[:sent_left],
                parent_entity_context,
                present_name_sets,
            ):
                continue
            if not self._domain_matches(
                entry,
                clause_context,
                clause_start,
                sentence_prefix,
                list_header_context,
            ):
                continue
            distance = self._metric_distance(
                entry,
                clause_context,
                clause_start,
                prior_sentence_context,
                list_header_context,
            )
            if distance is None:
                continue
            expected = self._value_in_unit(entry, token_unit)
            if expected is None:
                continue
            candidates.append((distance, entry, expected))
        if not candidates:
            return []
        nearest = min(distance for distance, _entry, _expected in candidates)
        matched: list[EvidenceEntry] = []
        for distance, entry, expected in candidates:
            if nearest[0] < 120:
                if distance[0] > nearest[0] + 2:
                    continue
            elif distance != nearest:
                continue
            actual = abs(expected)
            if entry.unit in {"count", "row"}:
                if actual == token:
                    matched.append(entry)
                continue
            if actual != 0 and token == 0:
                continue
            exponent = int(token.as_tuple().exponent)
            if (
                exponent >= 0
                and token_unit in {"wan_yuan", "yi_yuan", "percent", "ratio"}
                and actual != 0
                and abs(actual - token) / actual > Decimal("0.05")
            ):
                continue
            quantum = Decimal(1).scaleb(exponent)
            try:
                if actual.quantize(quantum, rounding=ROUND_HALF_UP) == token:
                    matched.append(entry)
            except InvalidOperation:
                continue
        return matched

    def match_token(
        self,
        source: str,
        masked: str,
        start: int,
        end: int,
        token: Decimal,
        *,
        negative: bool | None,
        allowed_entries: frozenset[EvidenceEntry] | None = None,
    ) -> bool:
        return bool(
            self.match_token_entries(
                source,
                masked,
                start,
                end,
                token,
                negative=negative,
                allowed_entries=allowed_entries,
            )
        )

    def rejection_for(
        self,
        source: str,
        masked: str,
        start: int,
        end: int,
        token: str,
        *,
        problem_code: str = "ungrounded_number",
    ) -> EvidenceRejection:
        sent_left = 0
        for s_match in _SENTENCE_BREAK_RE.finditer(source, 0, start):
            sent_left = s_match.end()
        clause_context, clause_start = _clause_context(source, start, end)
        clause_abs_left = start - clause_start
        prior_sentence_context = (
            source[sent_left:clause_abs_left][-160:] if clause_abs_left > sent_left else ""
        )
        candidates = [
            (distance, entry)
            for entry in self.entries
            if (
                distance := self._metric_distance(
                    entry, clause_context, clause_start, prior_sentence_context
                )
            )
            is not None
        ]
        if candidates:
            nearest = min(distance for distance, _entry in candidates)
            entry = next(entry for distance, entry in candidates if distance == nearest)
            return EvidenceRejection(problem_code, entry.metric_key, entry.json_path, token)
        return EvidenceRejection(problem_code, "", "", token)
