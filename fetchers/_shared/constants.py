"""新经销生意参谋 — 常量定义"""

import os

# 数据存储目录
DATA_DIR = os.path.expanduser(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data"))
RAW_DIR = os.path.join(DATA_DIR, "raw")
REPORTS_DIR = os.path.join(DATA_DIR, "reports")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
DATA_QUALITY_FILE = os.path.join(REPORTS_DIR, "data_quality_summary.json")
BIG_LEDGER_FILE = os.path.join(DATA_DIR, "big_ledger.json")
BIG_LEDGER_TEMPLATE_FILE = os.path.join(REPORTS_DIR, "big_ledger_template.json")
MANUFACTURER_FEES_FILE = os.path.join(DATA_DIR, "manufacturer_fees.json")
MANUFACTURER_FEES_TEMPLATE_FILE = os.path.join(REPORTS_DIR, "manufacturer_fees_template.json")
MANUFACTURER_FEE_ALERTS_FILE = os.path.join(REPORTS_DIR, "manufacturer_fee_alerts.json")
RECEIVABLES_FILE = os.path.join(DATA_DIR, "receivables.json")
RECEIVABLES_TEMPLATE_FILE = os.path.join(REPORTS_DIR, "receivables_template.json")
RECEIVABLES_ALERTS_FILE = os.path.join(REPORTS_DIR, "receivables_alerts.json")

# 标准数据文件路径
SALES_CSV = os.path.join(DATA_DIR, "sales.csv")
INVENTORY_CSV = os.path.join(DATA_DIR, "inventory.csv")
STORES_CSV = os.path.join(DATA_DIR, "stores.csv")
# 扩展财务/采购/仓配标准文件（可选，由具备对应只读权限的 ERP 抓取器生成）
RECEIVABLES_CSV = os.path.join(DATA_DIR, "receivables.csv")
PAYABLES_CSV = os.path.join(DATA_DIR, "payables.csv")
PAYMENTS_CSV = os.path.join(DATA_DIR, "payments.csv")
PURCHASES_CSV = os.path.join(DATA_DIR, "purchases.csv")
FEES_CSV = os.path.join(DATA_DIR, "fees.csv")
INVENTORY_MOVES_CSV = os.path.join(DATA_DIR, "inventory_moves.csv")

# 标准 sales.csv 字段（v2.4 扩展：增加订单级、人员、时间、退货、签收差异等字段）
SALES_COLUMNS = [
    # —— 基础（旧版 16 列，保留兼容） ——
    "order_id", "order_date", "store_id", "store_name",
    "sku_id", "sku_name", "category", "brand",
    "quantity", "unit_price", "cost_price",
    "amount", "cost_amount", "gross_profit",
    "delivery_cost", "promotion_cost",
    # —— 订单级新字段（来自 /toliman/report/sales/detail 端点） ——
    "origin_order_no",        # 真实业务单号示例（如 XD20260101000001）
    "salesman_id", "salesman_name",      # 业务员
    "deliver_id", "deliver_name",        # 配送员
    "business_attr", "business_attr_name",  # CX=促销 / SX=常规
    "area_id", "area_name",              # 门店所在区域
    "warehouse",                         # 出库仓库（如舟谱 warehouseName）
    "store_group", "store_grade",        # 门店分组、等级
    "settle_method",                     # 结算方式（现结/月结）
    "bill_from",                         # 订单来源（线下/店管家）
    "dept_name",                         # 部门
    "order_note",                        # 订单备注
    "contact_name", "contact_tel",       # 门店联系人（PII，默认导入置空）
    # —— 时间链（订单全流程，用于供应链/配送时效分析） ——
    "submit_time", "approve_time", "stock_time",
    "sign_time", "settle_time", "complete_time",
    # —— 退货 / 签收差异 ——
    "return_amount", "return_quantity",          # 退货金额、退货基本单位数量
    "sign_diff_amount", "sign_diff_quantity",    # 签收差异金额、数量
    # —— 数据置信字段（可选，缺失时由 dealer-data-quality 自动判断风险） ——
    "source_system", "source_table", "account_set",
    "return_source", "data_confidence",
    "order_status", "unit_basis",
    "line_no", "order_doc_no", "order_line_no",  # 本行号、独立退货所指原销售单号和行号
]

# 标准 inventory.csv 字段
INVENTORY_COLUMNS = [
    "sku_id", "sku_name", "category", "brand",
    "quantity", "available_quantity", "unit_cost", "total_value",
    "expiry_date", "last_sale_date", "avg_daily_sales",
    "days_of_stock", "warehouse",
    # —— 数据置信字段（可选） ——
    "stock_basis", "stocktake_at", "unit_basis", "data_confidence",
]

# 标准 stores.csv 字段
STORES_COLUMNS = [
    "store_id", "store_name", "area", "store_type",
    "tier", "salesperson", "monthly_target"
]

# 扩展标准 CSV 字段（应收快照 / 应付快照 / 资金流水与回款 / 采购入库 / 费用支出 / 库存调整异动）
RECEIVABLES_COLUMNS = [
    "snapshot_date", "store_id", "store_name",
    "begin_balance", "period_ar", "period_paid", "balance",
    "days_since_last_sale", "salesman_name", "area_name",
]

# 应收账龄与合同逾期可选扩展列（与标准 9 表契约向后兼容，ERP 原生提供时写入）
RECEIVABLES_AGING_OPTIONAL_COLUMNS = [
    "snapshot_scope",
    "bucket_0_30", "bucket_31_60", "bucket_61_90", "bucket_91_plus", "bucket_unknown",
    "credit_balance",
    "overdue_1_30", "overdue_31_60", "overdue_61_plus", "overdue_unknown",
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

INVENTORY_MOVES_COLUMNS = [
    "doc_no", "line_no", "business_date", "source_doc_no",
    "move_kind", "direction", "warehouse",
    "sku_id", "sku_name", "category", "brand", "unit_basis",
    "quantity", "cost_amount", "reason",
]

# 列名映射（管家婆/金蝶/通用 → 标准字段）
COLUMN_ALIASES = {
    "order_id": [
        "订单号", "单号", "订单编号", "单据编号", "凭证号",
        "orderId", "orderNo", "billNo", "saleOrderNo", "salesOrderNo",
    ],
    "order_date": [
        "日期", "订单日期", "开单日期", "单据日期", "出库日期", "销售日期",
        "orderDate", "billDate", "saleDate", "workDate", "createTime",
    ],
    "store_id": [
        "客户编号", "门店编号", "客户编码", "客户ID",
        "consumerId", "customerId", "storeId",
    ],
    "store_name": [
        "客户名称", "门店名称", "客户简称", "客户全称", "购货单位",
        "consumerName", "customerName", "storeName",
    ],
    "sku_id": [
        "商品编号", "商品编码", "货品编号", "产品编码", "SKU编号", "条码",
        "goodsId", "skuId", "productId", "articleNumber", "barcode",
    ],
    "sku_name": [
        "商品名称", "货品名称", "产品名称", "品名", "商品全称", "SKU名称",
        "goodsName", "skuName", "productName", "name",
    ],
    "category": [
        "品类", "分类", "商品分类", "类别", "商品类别", "一级分类",
        "categoryName", "goodsTypeName",
    ],
    "brand": ["品牌", "品牌名称", "brandName", "brand"],
    "quantity": [
        "数量", "销售数量", "出库数量", "发货数量", "实发数量",
        "quantity", "qty", "saleNum", "stockNum", "stockQty",
    ],
    "unit_price": [
        "单价", "销售单价", "售价", "零售价", "出库单价",
        "unitPrice", "salePrice", "price", "retailPrice",
    ],
    "cost_price": [
        "成本价", "进价", "成本单价", "进货价", "采购价",
        "costPrice", "purchasePrice", "basePurchase", "pkgPurchase",
    ],
    "amount": [
        "金额", "销售金额", "销售额", "合计金额", "出库金额",
        "amount", "saleAmount", "totalAmount",
    ],
    "cost_amount": [
        "成本金额", "成本合计", "进货金额",
        "costAmount", "totalCost", "purchaseAmount",
    ],
    "gross_profit": ["毛利", "毛利额", "利润", "grossProfit", "profitAmount", "profit"],
    "delivery_cost": [
        "配送费", "运费", "物流费", "配送成本",
        "deliveryCost", "freight", "logisticsCost",
    ],
    "promotion_cost": [
        "促销费", "促销费用", "折扣", "优惠",
        "promotionCost", "discountAmount", "couponAmount",
    ],
    # —— v2.4 新字段别名（供 file 模式列名映射） ——
    "origin_order_no": ["原始单号", "业务单号", "外部单号", "originStr"],
    "line_no": ["本单行号", "行号", "lineNo"],
    "order_doc_no": ["原销售单号", "原订单号", "originalSalesOrderNo"],
    "order_line_no": ["原销售行号", "原订单行号", "originalSalesOrderLineNo"],
    "salesman_id": ["业务员编号", "salesmanId"],
    "salesman_name": ["业务员", "销售员", "salesmanName"],
    "deliver_id": ["配送员编号", "deliverId"],
    "deliver_name": ["配送员", "送货员", "deliverName"],
    "business_attr": ["业务属性", "businessAttr"],
    "business_attr_name": ["业务属性名称", "促销标记", "businessAttrName"],
    "area_id": ["区域编号", "areaId"],
    "area_name": ["区域", "areaName"],
    "store_group": ["门店分组", "客户分组", "groupName"],
    "store_grade": ["门店等级", "客户等级", "gradeName"],
    "settle_method": ["结算方式", "settleMethod", "settleMethodName"],
    "bill_from": ["订单来源", "billFrom"],
    "dept_name": ["部门", "deptName"],
    "order_note": ["订单备注", "备注", "orderNote"],
    "contact_name": ["联系人", "contactName"],
    "contact_tel": ["联系电话", "contactTel"],
    "submit_time": ["下单时间", "提单时间", "submitTime"],
    "approve_time": ["审核时间", "approveTime"],
    "stock_time": ["出库时间", "stockTime"],
    "sign_time": ["签收时间", "signTime"],
    "settle_time": ["结算时间", "settleTime"],
    "complete_time": ["完成时间", "completeTime"],
    "return_amount": ["退货金额", "financeReturnAmount"],
    "return_quantity": ["退货数量", "financeReturnBaseQuantity"],
    "sign_diff_amount": ["签收差异金额", "signDifferenceAmount"],
    "sign_diff_quantity": ["签收差异数量", "signDifferenceBaseQuantity"],
    "source_system": ["数据来源", "来源系统", "sourceSystem", "systemName"],
    "source_table": ["来源表", "sourceTable", "tableName"],
    "account_set": ["账套", "账套名称", "accountSet", "accountName"],
    "return_source": ["退货口径", "退货来源", "returnSource"],
    "data_confidence": ["数据置信度", "confidence", "dataConfidence"],
    "unit_cost": [
        "库存单价", "库存成本", "成本价", "进价",
        "unitCost", "costPrice", "purchasePrice", "basePurchase",
    ],
    "total_value": [
        "库存金额", "库存总额", "库存成本合计",
        "totalValue", "stockAmount", "stockValue",
    ],
    "expiry_date": [
        "保质期至", "到期日期", "有效期至", "过期日期", "效期",
        "expiryDate", "expireDate", "shelfLifeDate",
    ],
    "last_sale_date": [
        "最后销售日期", "最近出库日期", "最近销售",
        "lastSaleDate", "latestSaleDate", "lastOutDate",
    ],
    "avg_daily_sales": [
        "日均销量", "日均出库", "avgDailySales", "avgDailySale", "dailySales",
    ],
    "days_of_stock": [
        "可售天数", "库存天数", "存货天数",
        "daysOfStock", "stockDays", "availableDays",
    ],
    "warehouse": [
        "仓库", "仓库名称", "存放仓库", "warehouseName",
        "consumerWarehouseName", "storehouseName",
    ],
    "stock_basis": ["库存口径", "库存来源", "stockBasis"],
    "stocktake_at": ["盘点时间", "盘点日期", "stocktakeAt", "stocktakeDate"],
    "unit_basis": ["单位口径", "计量单位口径", "unitBasis"],
    "area": ["区域", "片区", "地区", "areaName", "regionName"],
    "store_type": [
        "门店类型", "客户类型", "渠道类型", "业态", "客户分组",
        "storeType", "consumerType", "customerType", "channelName", "groupName",
    ],
    "tier": ["等级", "客户等级", "门店等级", "级别", "tier", "levelName", "gradeName"],
    "salesperson": [
        "业务员", "销售员", "负责人", "跟单人",
        "salesmanName", "managerName", "workOperName", "ownerName",
        "consumerManagerName", "serviceStaffName",
    ],
    "monthly_target": [
        "月目标", "目标金额", "月度目标",
        "monthlyTarget", "monthTarget", "targetAmount",
    ],
}

# 四象限分类名称
QUADRANT_NAMES = {
    "star": "明星产品",
    "cash_cow": "金牛产品",
    "traffic": "流量产品",
    "problem": "问题产品",
}

# 库存健康评分权重
INVENTORY_HEALTH_WEIGHTS = {
    "turnover_score": 0.30,     # 周转天数得分
    "oos_score": 0.25,          # 缺货率得分
    "overstock_score": 0.25,    # 积压比例得分
    "expiry_score": 0.20,       # 临期风险得分
}

# 行业默认参数（副食为默认）
DEFAULT_INDUSTRY_PARAMS = {
    "industry": "副食",
    "sku_count_range": "200-1000",
    "avg_shelf_life_months": 9,
    "expiry_warning_ratio": 1/3,        # 剩余保质期 < 1/3 时预警
    "healthy_turnover_days": [15, 35],   # 合理周转天数范围
    "margin_range": [0.14, 0.26],        # 毛利率合理区间
    "delivery_frequency": "周2-3次",
    "oos_days_threshold": 3,             # 连续N天无库存=缺货
    "overstock_days_threshold": 60,      # 超过N天未动销=积压
    "loss_order_threshold": 0,           # 毛利 < 配送成本=赔钱订单
}

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 自动预警阈值（可通过 config.json 覆盖）
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
DEFAULT_ALERT_THRESHOLDS = {
    "stockout_dos_days": 3,             # 缺货阈值（可售天数）
    "customer_lost_days": 14,           # 客户流失（天）
    "customer_sleep_days": 7,           # 客户沉睡（天）
    "sales_drop_red_pct": -0.30,        # 销售暴跌红灯（日环比）
    "sales_drop_yellow_pct": -0.15,     # 销售下滑黄灯（日环比）
    "overstock_days": 60,               # 库存积压（天）
    "cooldown_hours": 4,                # 同一告警冷却时间（小时）
}

# Watchdog 状态文件
ALERT_STATE_FILE = os.path.join(DATA_DIR, "last_alert_state.json")

# 有效角色列表
VALID_ROLES = ["boss", "ops", "sales", "warehouse", "finance"]

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# v3.0 新增 — 自动化扩展支持
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

# 客户画像(memory)与 OpenClaw 配置
OPENCLAW_HOME = os.path.expanduser(os.environ.get("DEALER_OPENCLAW_HOME", "~/.openclaw"))
WORKSPACE_DIR = os.path.expanduser(
    os.environ.get("DEALER_WORKSPACE", os.path.join(OPENCLAW_HOME, "workspace"))
)
MEMORY_DIR = os.path.join(WORKSPACE_DIR, "memory")
PROFILE_FILE = os.path.join(MEMORY_DIR, "profile.md")
OPENCLAW_CONFIG_FILE = os.path.join(OPENCLAW_HOME, "openclaw.json")

# 新闻模块
NEWS_SOURCES_FILE = os.path.join(WORKSPACE_DIR, "shared", "news_sources.json")
NEWS_CACHE_DIR = os.path.join(DATA_DIR, "news_cache")
NEWS_ERROR_LOG = os.path.join(REPORTS_DIR, "news_errors.log")

# DeepSeek API
DEEPSEEK_API_BASE = "https://api.deepseek.com/v1"
DEEPSEEK_DEFAULT_MODEL = "deepseek-chat"

# 11 大行业(install.sh 下拉选项)
INDUSTRY_LIST = [
    "副食", "饮料", "粮油", "调味", "日化", "百货",
    "乳品", "冻品", "纸品", "啤酒", "白酒",
]

# 行业标签 → industry_params.py 的基准参数映射
INDUSTRY_PARAM_MAPPING = {
    "副食": "副食",
    "饮料": "饮料",
    "粮油": "粮油",
    "调味": "调味",
    "日化": "日化",
    "百货": "百货",
    "乳品": "乳品",
    "冻品": "冻品",
    "纸品": "纸品",
    "啤酒": "啤酒",
    "白酒": "白酒",
    "食品": "副食",
    "休闲食品": "副食",
    "烘焙": "副食",
    "调味品": "调味",
    "冷冻食品": "冻品",
    "酒水": "白酒",
}

# 功能开关默认值(install.sh 写 config.json 用)
DEFAULT_FEATURE_FLAGS = {
    "daily_recap": True,            # M1 早报昨日复盘段
    "industry_news": True,          # M2.1 行业新闻 TOP 5
    "newdistribution_news": False,  # M2.2 新经销公众号(等 API 就绪)
    "deep_watchdog": True,          # M3 12 小时深扫
}

# 新闻模块默认配置
DEFAULT_NEWS_CONFIG = {
    "industry_rss": {
        "top_count": 5,
        "cache_hours": 12,
        "fetch_timeout_seconds": 10,
    },
    "newdistribution": {
        "enabled": False,
        "api_url": "",
        "token": "",
    },
}

# v3.0 新增预警阈值(深扫维度)
DEFAULT_DEEP_WATCHDOG_THRESHOLDS = {
    "weekly_drop_pct": -0.15,              # 周累计跌幅 ≥ 15% 触发周复盘异常
    "new_customer_followup_days": 7,       # 新增 7 天首单未跟进
    "sleep_wakeup_days": 14,               # 沉睡 14 天唤醒
    "big_customer_drop_pct": -0.50,        # 大客户订货频次掉 50%
    "big_customer_top_pct": 0.20,          # TOP 20% 定义大客户
    "new_sku_coverage_days": 30,           # 新品 30 天铺市评估窗口
    "new_sku_coverage_threshold": 0.30,    # 30% 的活跃门店未铺市触发
    "category_drop_pct": -0.20,            # 品类周环比跌 20% 触发跨技能联动
}
