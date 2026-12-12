# 舟谱云管家（Zhoupu ERP）只读接口路径、参数、字段与避坑手册

> **适用范围**：`fetchers/zhoupu/`（v1.3.7+），面向所有需要理解、复用、排障或扩展舟谱云管家数据拉取能力的 AI 助手与开发者。  
> **安全声明**：本文档所有路径均经真实只读会话验证且 **100% 通过 `fetchers/_shared/readonly_guard.py` 只读守卫**；文中所有示例值均为脱敏合成占位，不含任何真实企业数据、账号或凭据。  
> **通用 8 表标准契约与下游 PostgreSQL 映射**：见 [`docs/erp-fetch-playbook.md`](../../docs/erp-fetch-playbook.md)。

---

## 一、域名、鉴权与请求头规范

| 项目 | 规范值 | 说明 |
|---|---|---|
| **API 网关 Host** | `https://portal.zhoupudata.com` | **注意不是 `erp.zhoupudata.com`**（后者在无完整浏览器上下文时常返回空响应）。域名白名单严格限定 `*.zhoupudata.com` 且仅允许 HTTPS。 |
| **登录入口** | `https://portal.zhoupudata.com/` | 勾选「两周内免登录」后签发的 JWT 有效期约 **14 天**。 |
| **鉴权方式** | Header `Authorization: Bearer <jwt>` | JWT payload 为标准三段 Base64URL JSON，解码后可提取 `cid`（或 `saasCid`/`companyId`）、`uid`（或 `userId`）与过期时间戳 `exp`（缺 `exp` 或已过期必须 Fail-Closed 拒收）。 |
| **必备请求头** | `Content-Type: application/json;charset=UTF-8`<br>`Accept: application/json, text/plain, */*`<br>`apiversion: 51`<br>`cid: <cid>`<br>`SaasCid: <cid>`<br>`User-Agent: Chrome/...` | 缺少 `apiversion` / `cid` / `SaasCid` 时部分 `/toliman/` 或 `/saas/pro/` 接口会返回鉴权错误或空体；可选头 `Env-a` 按会话透传。 |
| **公共参数注入** | POST：JSON body 自动补 `"cid"`、`"uid"`<br>GET：QueryString 携带 `cid`、`uid` | 见 [`import_data.py`](import_data.py) `ZhoupuClient.request_json()`。 |
| **标准分页参数** | `current`、`pageNum`（从 `1` 开始）<br>`size`、`pageSize`（默认 `200`，内置防服务端页长钳制） | 不同微服务（`toliman` / `saas/pro` / `redcoast`）识别的页码字段名不统一，同时传 4 个键最稳妥；`fetch_paged()` 保持请求 `pageSize` 恒定防偏移重叠，并自动校准服务端限流页长。 |
| **响应记录提取** | 依次查找 `data` / `obj` / `result`：<br>若为 `list` 直接返回；若为 `dict` 依次取 `records` / `rows` / `list` / `items` | 总数依次取 `total` / `totalCount` / `totalNum` / `totalRecords` / `totalElements` / `count`。**严禁把 `"size"` 当成总条数！** |
| **合规获取令牌（严禁无痕）** | ① **首选零 F12（v1.6.4）**：`uv run smb fetch run zhoupu --tenant default --days 30 --manual`（默认拉起独立非无痕原生 Edge/Chrome 窗口 + 本机回环 CDP，绝不扫日常 Cookie 库，登完+拖滑块当场自动拿牌抓数；不可用时自动回退一次 WebView 20 秒自检熔断）<br>② **二级熔断（只触发一次）**：一旦报 `BROWSER_CDP_UNAVAILABLE` / `WEBVIEW_BLANK_SCREEN` / `WEBVIEW_MSHTML_FALLBACK` 或受阻，立即用电脑原生正常浏览器（`--open-system-browser` / `Start-Process` / `open`）亲登后复制 **`Copy as cURL (cmd/bash)`** / **`Copy as PowerShell`** / **`copy(document.cookie)`** / `authorization` 任一种格式经 `Get-Clipboard` / `pbpaste \| uv run smb fetch run zhoupu --tenant default --days 30 --token-stdin` 导入 | **严禁使用无痕/隐私模式、WorkBuddy 等 AI 内置浏览器或 Playwright 过滑块（必失败），也严禁自动扫描用户浏览器 Cookie 库**；令牌仅原子 `0600` 写入 `$SHANGMAO_HOME/token_cache/zhoupu_session.json`。 |

---

## 二、全量 11 个已验证只读接口总览

| # | 模块 | Method | 精确路径 | 时间切片 / 查询策略 | 产出标准 CSV | 下游解锁表 | 权限降级 |
|---|---|---|---|---|---|---|---|
| 1 | 商品档案 | `POST` | `/saas/pro/goods-price-plan/page` | 全量分页（无日期参数） | 补齐品类、品牌与单位，不向历史销售回填档案进价 | `std_products` | 核心必需 |
| 2 | 销售明细（含退货/时间链/仓库） | `POST` | `/toliman/report/sales/detail` | **按 7 天切片**（`submitTimeFrom`/`submitTimeTo`） | `sales.csv` | `std_sales_orders`、`std_sales_order_lines`、`std_returns`、`std_return_lines`、`std_deliveries`、`std_delivery_lines` | 核心必需 |
| 3 | 主实时库存（移动平均成本） | `POST` | `/toliman/stock/report/query-realtime-stock-search` | 全量实时快照（整页 SHA-256 防截断） | `inventory.csv`（主口径） | `std_inventory_snapshots` | 核心必需 |
| 4 | 批次实时库存（到期效期） | `POST` | `/toliman/stock/report/query-realtime-stock-batch` | 全量实时快照，仅合并正库存最早 `expiredDate` | 合并写入 `inventory.csv` `expiry_date` | `std_inventory_snapshots.expiry_date`（临期/过期死货） | 独立降级 |
| 5 | 客户/门店档案 | `POST` | `/redcoast/store-query/search` | 全量分页（`docState: 1`） | `stores.csv` | `std_customers`、`std_assignments` | 失败可从销售反推 |
| 6 | 客户应收/预付快照 | `POST` | `/toliman/funds/receipt-note-summary` | `beginDate="2015-01-01"`、`endDate=today`、`contactType=0` | `receivables.csv` | `std_ar_snapshots` | 独立降级 |
| 7 | 资金收支与回款明细 | `POST` | `/saas/pro/account/list-account-in-out-detail` | **按 7 天切片**（`startDate`/`endDate`） | `payments.csv` | `std_payments`、`std_bank_receipts`、`std_fee_items`（手续费） | 独立降级 |
| 8 | 采购单日期索引 | `POST` | `/saas/pro/web/purchase-order-bill/bill-list` | 全查询窗拉单头，提取有采购单的活跃日期集合 | 仅作 #9 日期索引 | — | 失败回退周探测 |
| 9 | 采购财务汇总（按日精确） | `POST` | `/toliman/report/purchase/summary-new` | 按 #8 活跃日期**逐日**拉取（`dimList="goods,supplier,warehouse"`） | `purchases.csv` | `std_purchase_orders`、`std_purchase_order_lines` | 独立降级 |
| 10 | 支出费用分类汇总 | `GET` | `/saas/pro/report/expenditure/category-summary` | 全分页 + **稀疏二分精确归日** + `0.01` 元守恒校验 | `fees.csv` | `std_fee_items` | 独立降级 |
| 11 | 库存盘盈盘亏调整 | `POST` | `/toliman/stock/adjust/report/summary` | 全窗探空 → 按周跳空 → 逐日拉取（`dimList=["goods","warehouse"]`） | `inventory_moves.csv` | `std_inventory_moves` | 独立降级 |

---

## 三、逐接口请求模板与完整字段映射字典

### 接口 1：商品档案 `POST /saas/pro/goods-price-plan/page`
- **Request Payload**：
  ```json
  { "current": 1, "pageNum": 1, "pageSize": 200, "size": 200 }
  ```
- **关键响应字段**：

| 舟谱 JSON 字段 | 映射用途 | 避坑说明 |
|---|---|---|
| `goodsId` / `id` / `articleNumber` / `barcode` | `sku_id` 索引键 | 统一转文本保留前导零 |
| `goodsName` / `name` | `sku_name` | — |
| `goodsTypeName` / `categoryName` | `category` | 补全销售/库存缺失品类 |
| `brandName` | `brand` | 补全品牌 |
| `baseUnitName` / `unitName` | `unit_basis` | 基本计量单位名称 |
| `basePurchase` / `baseCostPrice` / `costPrice` | 档案参考价 | 不作销售记账成本，不与整箱进价混用 |

---

### 接口 2：销售明细 `POST /toliman/report/sales/detail`
- **Request Payload**（按 <=7 天切段，避免深分页超时及 `PSQLException`）：
  ```json
  {
    "submitTimeFrom": "2026-11-27",
    "submitTimeTo": "2026-12-03",
    "goodsIds": "", "consumerIds": "", "salesmanIds": "", "subTypeList": "",
    "orderStateIds": "", "settlementStateIds": "", "brandIds": "", "categoryIds": "",
    "costPriceType": "MOVE_COST_PRICE",
    "areaIds": "", "groupIds": "", "gradeIds": "", "deliverIds": "", "warehouseIds": "",
    "current": 1, "pageNum": 1, "pageSize": 200, "size": 200
  }
  ```
- **关键响应字段映射**：

| 舟谱 JSON 字段 | `sales.csv` 列名 | 下游 `std_*` 落库与口径说明 |
|---|---|---|
| `originStr`（优先） / `orderId` | `origin_order_no` / `order_id` | 真实业务单号（如 `XD20261201000001`）→ `std_sales_orders.doc_no` |
| `orderDate` / `workDate` / `submitTime` | `order_date` | 营业日 `YYYY-MM-DD`；缺失留空不填今天 |
| `consumerId` / `consumerName` | `store_id` / `store_name` | 客户档案与订单客户 |
| `goodsId` / `goodsName` / `categoryName` / `brandName` | `sku_id` / `sku_name` / `category` / `brand` | 商品档案与销售明细行 |
| `baseUnitName` | `unit_basis` | 基本单位名（与下方基本单位数量/单价严格同口径） |
| `financeSalesBaseQuantity`（优先） / `salesPlanBaseQuantity` | `quantity` | 基本单位销量；注意数值可能带千分位逗号或中文单位，须 `_clean_number` 清洗 |
| `baseSalesPrice` | `unit_price` | 显式 `0`（赠品）保留 `"0.00"`，真正缺值留空 `""` |
| `financeSalesAmount`（优先） / `salesPlanAmount` | `amount` | 显式 `0` 保留 `"0.00"`；若 `financeSalesAmount == 0` 而 `salesPlanAmount != 0` 标 `order_status="pending"` |
| `baseCostPrice` / `financeCostAmount` | `cost_price` / `cost_amount` | **严格仅取移动平均基本单位成本**；缺成本留空不补 0 |
| `financeSalesBaseQuantity` / `baseUnitName` | `source_base_qty` / `source_base_unit` | 保留交易行的基本数量与计量单位。计划数量、交易单位或档案补齐的单位不能作为核实依据 |
| `financeCostAmount` / `baseCostPrice` | `source_cost_amount` / `source_cost_price` | 保留交易行源金额及源单价的原始精度。缺值留空，禁止将计算结果写入来源列 |
| `financeProfit` | `gross_profit` | 保留原始零值，禁止以预计毛利作实记成本 |
| 成本来源 | `data_confidence` | `financeCostAmount` 或 `baseCostPrice` 表示源字段。估算值、单位不明、双零、明细冲突、无法由整数分单价逐分还原的行均待核。旧版销售明细缺来源的成本需另取证 |
| `lineNo`、`originalSalesOrderNo`、`originalSalesOrderLineNo`（若提供） | `line_no`、`order_doc_no`、`order_line_no` | 独立退货只在原单、客户、商品和单位可唯一定位时关联。有原行号时须一致。`originStr` 只代表本单，不用来猜原单 |
| `orderStateName` / `settlementStateName` | `order_status` | 识别 `cancelled`（作废/取消，剔除） / `pending`（待审/待财务确认，分列） / `confirmed` |
| `warehouseName` | `warehouse` | 真实出库仓库 → 按 `(doc_no, stock_date, warehouse)` 拆出 `std_deliveries` |
| `salesmanName` / `areaName` | `salesman_name` / `area_name` | 写入 `std_assignments` 与 `std_sales_orders.route_name` |
| `submitTime` / `approveTime` / `stockTime` / `signTime` / `settleTime` / `completeTime` | 对应 `*_time` | `stockTime` 触发生成 L2 出库单 `std_deliveries` |
| `financeReturnAmount` / `financeReturnBaseQuantity` | `return_amount` / `return_quantity` | **关键实测坑**：未退货行舟谱 JSON 返回空串 **`""`** 或 `null`！因接口 schema 显式携带该键，存在键且值为 `""`/`None` 时须规范为 `"0.00"` / `"0"`，才能让该日 `returns` 覆盖度标 `complete` 并解锁退货率与净销！ |
| `signDifferenceBaseQuantity` / `signDifferenceAmount` | `sign_diff_quantity` / `sign_diff_amount` | 与 `signTime` 联合计算 `std_delivery_lines.signed_base_qty` |
| `contactName` / `contactTel` | **强制置空 `""`** | PII 隐私红线，绝不落盘 |

#### 标准包核对规则

- `line_no` 是本单行号。`order_doc_no` 和 `order_line_no` 指向退货对应的原销售单及原行。仅清理两端空白和表格整数尾部的 `.0`，保留前导零。现场是否提供这些字段须另行确认，不能从 `id`、商品编号、分页位置或文件顺序推断。
- 销售、负数退货、独立退货及同行退货保留真实本单行号，缺号时标记 `file_ordinal`。内部定位号只用于同一次转换。相同来源行号重复、无号且业务内容完全相同均拒收。核对 `bundle_row` 时从标准文件的第一个非空数据行算起，表头不计。
- 核实成本要求来源为 `zhoupu` 的 `toliman_report_sales_detail`，且来源数量、单位、交易成本与标准列一致。基本数量精确至三位小数，整数分成本单价乘基本数量须逐分还原行金额。缺凭据、仅补写 `data_confidence`、成本冲突或无法精确还原时保留待核。旧包需另取带交易凭据的标准包，在空库核对，复导无法补出历史成本。

---

### 接口 3 & 4：实时主库存 + 批次库存效期合并
- **主库存路径**：`POST /toliman/stock/report/query-realtime-stock-search`
- **批次效期路径**：`POST /toliman/stock/report/query-realtime-stock-batch`
- **共同 Request Payload**：
  ```json
  {
    "warehouseIds": [], "cwmSourceCidList": [], "brandIds": [], "mainSupplierIdList": [],
    "goodsState": "ENABLE", "stockType": "PHYSICAL", "unitDisplayType": "MIX_UNIT",
    "costPriceType": "MOVE_COST_PRICE", "showZeroStock": false,
    "dimList": [""], "warehouseType": 0, "states": [],
    "current": 1, "pageNum": 1, "pageSize": 200, "size": 200
  }
  ```
- **为什么必须“主库存为本 + 批次库只合并最早效期”**：
  - 实测对比显示：`query-realtime-stock-search` 使用**移动平均成本**（`baseCostPrice` / `physicalCostAmount`）且覆盖全部在库 `(warehouse, sku)`；
  - `query-realtime-stock-batch` 返回的是**参考成本**（`baseReferenceCostPrice` / `physicalReferenceCostAmount`，与移动平均成本存在约 +3.3% 偏差！）且可能漏掉极少数无批次管理的商品，但携带了约 89%+ 在库商品的真实 `expiredDate`！
  - 因此正确做法是：**`quantity`、`available_quantity`、`unit_cost`、`total_value` 100% 取自 `query-realtime-stock-search`**；另从 `query-realtime-stock-batch` 中筛选实物在库量 `physicalAllBaseQuantity > 0` 的批次，按 `(warehouseId, goodsId)` 与 `(warehouseName, goodsId)` 提取最早 `expiredDate` 合并到主库存行！
- **字段映射**：

| 来源接口 | 舟谱 JSON 字段 | `inventory.csv` 列名 | 说明 |
|---|---|---|---|
| `stock-search` | `goodsId` / `goodsName` / `categoryName` / `brandName` / `baseUnitName` | `sku_id` / `sku_name` / `category` / `brand` / `unit_basis` | 商品基础信息 |
| `stock-search` | `warehouseId` / `warehouseName` | `warehouse` | 仓库（同时用于与批次表关联） |
| `stock-search` | `physicalQuantity` | `quantity` | 实测与 `physicalBaseQuantity` 100% 相等（基本单位总实物量）；严禁用 `availableQuantity` 顶替 |
| `stock-search` | `availableQuantity` | `available_quantity` | 实测与 `availableBaseQuantity` 100% 相等（基本单位可售量） |
| `stock-search` | `baseCostPrice` / `physicalCostAmount` | `unit_cost` / `total_value` | 移动平均记账成本；**严禁回退取 `baseReferenceCostPrice` 或 `pkgCostPrice`** |
| `stock-batch` | `expiredDate`（过滤 `physicalAllBaseQuantity > 0` 取 `MIN`） | `expiry_date` | `YYYY-MM-DD`，解锁临期预警与过期死货雷达 |

---

### 接口 5：客户/门店档案 `POST /redcoast/store-query/search`
- **Request Payload**：
  ```json
  { "docState": 1, "current": 1, "pageNum": 1, "pageSize": 200, "size": 200 }
  ```
- **关键字段**：`id`/`consumerId` → `store_id`；`name`/`consumerName` → `store_name`；`areaName` → `area`；`groupName` → `store_type`；`gradeName` → `tier`；`consumerManagerName`/`serviceStaffName`/`salesmanName` → `salesperson`；`monthlyTarget` → `monthly_target`。

---

### 接口 6：客户应收/预付快照 `POST /toliman/funds/receipt-note-summary`
- **Request Payload**：
  ```json
  {
    "ifMergeShowReceive": false,
    "ifShowSubtotal": false,
    "ifShowZeroCurrent": false,
    "isAbnormal": false,
    "beginDate": "2015-01-01",
    "endDate": "2026-12-03",
    "contactType": 0,
    "groupingDims": ["settlerName"],
    "quickTimeType": 3,
    "ifShowZeroLeft": false,
    "current": 1, "pageNum": 1, "pageSize": 200, "size": 200
  }
  ```
- **关键实测发现**：
  - `contactType` 为必填整型（传 `null` 报 HTTP 400）；实测验证 `contactType=0` 是 `contactType=1` 与 `contactType=2` 的**严格超集**（`(1 ∪ 2) - 0 == ∅` 且还包含额外结算户）；
  - `beginDate` 设为 `"2015-01-01"` 才能把历史未清旧账全部带出（仅查近 30 天会漏掉 30 天内无新交易但仍有期末欠款的客户）；
  - `leftAmount` 存在正数（客户欠款）与负数（客户预付款），均须原样保留进 `receivables.csv` `balance` → `std_ar_snapshots.balance_cents`。
- **字段映射**：`settlerId`/`settlerCode` → `store_id`；`settlerName` → `store_name`；`beginAmount` → `begin_balance`；`receiptAmount` → `period_ar`；`receiptPaidAmount` → `period_paid`；`leftAmount` → `balance`；`daysSinceLastSale` → `days_since_last_sale`；`salesmanName` → `salesman_name`；`areaName` → `area_name`。

---

### 接口 7：资金收支明细 `POST /saas/pro/account/list-account-in-out-detail`
- **Request Payload**（按 <=7 天切段）：
  ```json
  {
    "accountIds": [], "ifContainsUnApproved": false, "ifContainsNormalCollect": true,
    "billTypes": [], "salesmanIds": [], "settlerIds": [], "supplierIds": [],
    "deptIds": [], "operatorIds": [],
    "startDate": "2026-11-27", "endDate": "2026-12-03",
    "current": 1, "pageNum": 1, "pageSize": 200, "size": 200
  }
  ```
- **实测枚举与清洗规则**：
  - `billType` 常见值：`CONSUMER_PAID`（客户收款）、`CONSUMER_PREPAY`（客户预收）、`CONSUMER_PREPAY_BACK`（预收退回）、`SUPPLIER_PAID`（供应商付款）、**`INIT`（账户期初余额标记，必须剔除！）**；
  - `traderType` 常见值：`STORE`（客户/门店）、`SUPPLIER`（供应商）、`None`；
  - `workTime`（格式 `YYYY-MM-DD HH:MM:SS`）作为 `business_date` 与 `posted_at`；
  - `billStr`（回退 `ZP-ACCT-{billId}` 或内容 SHA-1，绝不用行序 `idx`）作为 `doc_no`；
  - `income` / `expenditure` / `feeAmount` 均经 `_clean_number` 去逗号清洗；下游 `dealer_bundle.py` 将 `traderType == "STORE"` 且 `income > 0` 写入 `std_payments` + `std_bank_receipts`（按 `(doc_no, 客户哈希, 账户哈希)` 分键保跨批幂等），`feeAmount != 0` 写入 `std_fee_items`（科目 `资金手续费`）。

---

### 接口 8 & 9：采购单日期索引 + 逐日财务采购汇总
1. **日期索引**：`POST /saas/pro/web/purchase-order-bill/bill-list`
   ```json
   {
     "billType": "PURCHASE_ORDER",
     "workStartDate": "2026-11-27",
     "workEndDate": "2026-12-03",
     "filterCancelBill": true,
     "current": 1, "pageNum": 1, "pageSize": 200, "size": 200
   }
   ```
   - 从返回单头的 `workDateTime[:10]` 提取存在采购单的活跃日期集合（状态含 `SIGN` 已签收入库、`UN_APPROVED` 待审）。
2. **逐日商品×供应商×仓库采购汇总**：`POST /toliman/report/purchase/summary-new`
   ```json
   {
     "submitTimeFrom": "2026-12-03",
     "submitTimeTo": "2026-12-03",
     "goodsIds": "", "supplierIds": "", "warehouseIds": "",
     "dimList": "goods,supplier,warehouse",
     "type": "", "brandIds": "", "categoryIds": "", "deptIds": "",
     "submitTimeType": "submit_time",
     "unitDisplayType": "BASE_UNIT", "numUnitType": "NUM_UNIT",
     "orderStateIds": "", "salesmanIds": "", "orderBy": "", "orderType": "",
     "defaultSelectedIndex": 3, "orderQueryNote": "", "collectBillStr": "", "businessAttrIds": "",
     "current": 1, "pageNum": 1, "pageSize": 200, "size": 200
   }
   ```
- **实测对账证明与关键字段**：
  - 实测 7 天逐日汇总相加 vs 整段 7 天汇总：`amt_ratio = 1.000000`、`qty_ratio = 1.000000`；且 `financePurchaseAmount` 与 `bill-list` 中 `state == "SIGN"` 的 `stockInTotalAmount` 合计 **`ratio = 1.000000`**（精确到分，自动排除未审核与作废单！）；
  - **严格禁区**：只采信 `financePurchaseBaseQuantity`/`purchaseBaseQuantity` 与 `financePurchaseAmount`/`purchaseAmount`（以及采购退货 `financeReturnBaseQuantity`/`financeReturnAmount`），**严禁把未审计划量 `planPurchaseBaseQuantity` 混作已确认采购**！
  - 确定性单号：`doc_no = ZP-PO-{biz_date}-{sha1(supplier_name|warehouse)[:8]}`；采购退货自动生成 `PORET-{doc_no}`（`is_reversal=True`）；金额字段带千分位逗号（如 `"9,000.00"`），须 `_clean_number` 清洗。

---

### 接口 10：支出费用分类汇总 `GET /saas/pro/report/expenditure/category-summary`
- **Query Params**：
  ```text
  ?submitTimeFrom=2026-11-04&submitTimeTo=2026-12-03&submitTimeType=submit_time&defaultSelectedIndex=3&current=1&size=200&cid=<cid>&uid=<uid>
  ```
- **关键字段**：`billTypeId`、`billTypeName`（如 `客户费用单`）、`costSubjectTypeId`、`costSubjectTypeName`（如 `大店冲差、补差、特价`）、`amount`、`noTaxAmount`、`taxAmount`。
- **精确归日与防截断算法**（见 `_fetch_zhoupu_fees_by_date`）：
  1. **防服务端页长钳制全分页**：已知 `total` 时首轮短页自动校准有效页长且循环后强校验 `len(all_rows) >= observed_total`；未知 `total` 时绝不按短页提前退出，必须翻到空页或整页 SHA-256 重复页才止步（50 页上限抛错）；
  2. **稀疏二分精确归日**：先查全窗，若非零则二分 `[a, mid]` 与 `[mid+1, b]` 定位到具体发生日 `d`，生成确定性 `doc_no = ZP-FEE-{d}-{billTypeId}`、`line_no = {costSubjectTypeId}`；
  3. **0.01 元守恒硬门禁**：若左右子区间金额合计与父区间偏差 `> 0.01` 元，**直接抛错写入模块告警而不强压到区间末日**（彻底杜绝滑窗重跑生成新 `doc_no` 重复计费）。

---

### 接口 11：库存盘盈盘亏调整 `POST /toliman/stock/adjust/report/summary`
- **Request Payload**（全窗探空 → 按周跳空 → 逐日拉取）：
  ```json
  {
    "dimList": ["goods", "warehouse"],
    "submitTimeType": "submit_time",
    "operateTimeFrom": "2026-12-03",
    "operateTimeTo": "2026-12-03",
    "goodsIdList": [], "warehouseList": [], "brandIdList": [], "categoryIdList": [], "deptIdList": [],
    "costPriceType": "MOVE_COST_PRICE", "adjustTypeList": [],
    "unitDisplayType": "BASE_UNIT", "exportType": "mergeexport",
    "filterWmsMoveBill": false, "defaultSelectedIndex": 3,
    "orderBy": "", "orderType": "", "type": "STOCK_ADJUST",
    "current": 1, "pageNum": 1, "pageSize": 200, "size": 200
  }
  ```
- **关键字段与约束**：
  - `adjustType`: `1` = `盘盈`（`direction="gain"` → `to_warehouse=warehouseName, from_warehouse=NULL`）；`2` = `盘亏`（`direction="loss"` → `from_warehouse=warehouseName, to_warehouse=NULL`）；
  - `baseQuantity` 取绝对值（满足 `std_inventory_moves.base_qty >= 0`）；
  - `doc_no = ZP-ADJ-{biz_date}-{sha1(warehouse)[:8]}`，`line_no = {direction}-{goodsId}`，`adjustCostTotal` 记入 `cost_amount` 留痕。

---

## 四、实测 12 条高危踩坑速查表（帮后续 AI 少踩 10 小时坑）

| # | 现象 / 陷阱 | 实测根因 | 正确解法 |
|---|---|---|---|
| 1 | 销售已拉全，但看板「退货额/净销/退货率」仍显示「待核」 | `/toliman/report/sales/detail` 未退货行返回 `"financeReturnAmount": ""`（空串而非 `null`） | 仅在舟谱 JSON 显式包含 `financeReturnAmount`/`financeReturnBaseQuantity` 键时将 `""`/`None` 规范为 `"0.00"`/`"0"` |
| 2 | 实时库存拉到第 100 条就莫名停止 | ① 响应无 `total` 时曾误拿 `size=100` 当总数；② 按 key 排序后每页前 300 字符完全相同，前缀指纹误判重复页 | 绝不把 `size` 当 `total`；改用**整页完整 SHA-256 指纹**做防死循环去重 |
| 3 | 直接用批次库存替代主库存，总库存金额多出约 3.3% 且少几条 SKU | `query-realtime-stock-batch` 用的是 `baseReferenceCostPrice`（参考成本）且不含无批次 SKU | 以 `query-realtime-stock-search` 的移动平均成本为主，批次表**只合并正库存最早 `expiredDate`** |
| 4 | 调用 `/saas/pro/report/pay-record/summary` 被拦截 | 路径含 `pay` 命中 `readonly_guard.py` `WRITE_VERB_TOKENS` | **绝不放宽只读守卫**，改用 `/saas/pro/report/expenditure/category-summary` + `/saas/pro/account/list-account-in-out-detail` |
| 5 | 调 `/toliman/report/purchase/detail` 报 404，调 `summary-new` 传 `beginDate` 报 500 | 舟谱无 `/purchase/detail` 端点；`summary-new` 日期参数叫 `submitTimeFrom`/`submitTimeTo` | 先调 `/saas/pro/web/purchase-order-bill/bill-list` 取活跃日期，再逐日调 `/toliman/report/purchase/summary-new` |
| 6 | 采购金额解析报 `ValueError: could not convert string to float: '9,000.00'` | 舟谱采购/应收接口返回带千分位逗号的格式化金额字符串 | 所有数值统一经 `_clean_number()` 去逗号/百分号/尾部中文单位后再转换 |
| 7 | 未审核采购计划单混入采购总额 | `summary-new` 同时返回 `planPurchaseBaseQuantity` 与 `financePurchaseAmount` | 只采信 `financePurchase*`/`purchase*`，无已确认入库/退货量的纯计划行直接跳过；下游过滤 `cancelled`/`pending`/`draft` |
| 8 | 调 `/toliman/funds/receipt-note-summary` 传 `contactType: null` 报 400，或仅查近 30 天漏掉老欠款 | `contactType` 必填且 `0` 为全客户超集；短时间窗不展示期内无变动的老欠款 | 固定传 `contactType: 0` + `beginDate: "2015-01-01"` + `ifShowZeroLeft: false` |
| 9 | 资金流水里多出一条巨额期初行导致回款虚高 | `list-account-in-out-detail` 首行带 `billType: "INIT"` 账户期初标记 | 显式跳过 `billType == "INIT"` 与作废单；`std_payments` 仅记 `traderType == "STORE"` 且 `income > 0` |
| 10 | 调 `/toliman/stock/adjust/report/summary` 传 `dimList: ["bill", "goods"]` 报 500 | 该接口不支持 `bill` 维度 | 固定传 `dimList: ["goods", "warehouse"]`，按周跳空后逐日拉取 |
| 11 | 一次查 30～90 天销售明细深分页报 503/500 或 `PSQLException` | 大单量经销商超过 7 天即触发后端深分页超时 | 销售明细与资金明细默认按 **7 天切段**，叠加 429/5xx 指数退避重试 |
| 12 | Playwright 或无痕/InPrivate/AI 内置浏览器过滑块失败，或 Windows WebView2 白屏挂死 | 阿里云滑动验证拦截无痕/自动化特征；个别 Windows 机器缺乏 WebView2 运行时或窗口白屏导致卡死 | **严禁使用无痕模式或 AI 内置浏览器，也绝不连续弹窗！** `--manual` 已内置 20 秒白屏与 IE (`mshtml`) 内核自动关窗熔断；一旦失败立刻改用电脑原生 Edge/Chrome/Safari 正常窗口 + `--token-stdin`（已支持 `Copy as cURL (cmd/bash)` 等全部 7 种格式）或 `smb connectors` 导表 |

---

## 五、常用实测与自检命令速查

```sh
# 1) 只读探测凭证与网络连通性（不落盘任何业务数据）
uv run smb fetch run zhoupu --tenant default --dry-run

# 2) 一键拉取最近 7 天全套 8 表并无损入库本地 PostgreSQL
uv run smb fetch run zhoupu --tenant default --days 7 --json

# 3) 拉取最近 30 天全套 8 表（含跨月费用/采购/回款/盘点）
uv run smb fetch run zhoupu --tenant default --days 30 --json

# 4) 跑舟谱 8 表单元测试与真实 PostgreSQL 端到端契约测试
uv run pytest tests/unit/test_auto_fetch_and_dealer_bundle.py \
              tests/contract/test_v137_zhoupu_modules_pg_roundtrip.py -v
```
