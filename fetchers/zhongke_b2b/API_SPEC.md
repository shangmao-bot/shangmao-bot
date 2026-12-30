# 中科 B2B ERP（zksr.cn）只读接口与取数规范（`API_SPEC.md`）

> 本文档面向啄客AI（商贸Bot）开发者与接入 AI，依据 `fetchers/zhongke_b2b/zksr_auto_refresh.py` 源码整理，记录鉴权协议、分页规则、只读接口清单、标准表映射与踩坑速查。不含任何真实客户账号、密钥或业务明细。

## 一、认证与请求协议

1. **基址**：配置 `zksr_b2b.base_url`，缺省回落到源码常量 `DEFAULT_BASE_URL`（`https://b2badmin.zksr.cn/prod-api`）；运行前经 `validate_http_url(base_url, allowed_hosts=("zksr.cn",), allow_http=False)` 校验，仅允许 HTTPS 且域名为 `zksr.cn` 后缀。
2. **登录接口**：`POST <base_url>/auth/login`
   - `Content-Type: application/json`，请求体 `{"username": ..., "password": ...}`
   - 返回 `code=200` 为成功，`data.access_token` 为令牌，`data.expires_in` 为有效分钟数（缺省按 720 分钟即 12 小时记录）
   - 令牌写入 `<DATA_DIR>/.token`（`write_secure_json`；`SMB_SKIP_CONFIG_WRITE=1` 时跳过）
3. **业务请求头**（`api_request`）：`Authorization: Bearer <token>`、`Content-Type: application/json`、`Accept: application/json`
4. **成功判定**（`is_ok`）：业务接口 `code=0`，认证接口 `code=200`，两者均视为成功。
5. **令牌自动续期**：响应体 `code == 401` 或 HTTP `401` 时，把旧令牌加入 `_STALE_TOKENS`，用内存中的凭据自动重登一次并重试（`_allow_reauth=False` 防递归）；失败返回 `None`。
6. **路径拼接**：`path` 以 `http` 开头直接使用，否则自动拼到 `_BASE_URL` 后（缺 `/` 自动补）。

## 二、分页规则（`fetch_pages`）

| 项目 | 源码事实 |
|---|---|
| 分页字段 | `pageNo` / `pageSize`；`GET` 拼到 URL query，`POST` 写进 JSON body |
| 列表结构 | `data.list` + `data.total`；`data` 为 list 时直接取用，`total=None` |
| 默认值 | `page_size=200`、`max_pages=200`，每页间隔 `sleep(0.2)` |
| 终止条件 | 批次为空；或 `len(items) >= total`；或批次小于 `page_size` 且无声明总数；或达到 `max_pages`（记翻页告警） |
| 重复页熔断 | `page_fingerprint_sha256(batch)` 与前页相同 → 停止翻页并记告警 `_PAGINATION_WARNINGS` |
| 订单专有校验 | 仅 `path == "/trade/order/getOperatorOrderPageListNew"`：翻页期间 `total` 变化、订单缺 `orderNo`/`orderId` 或重复、最终唯一订单数 ≠ 声明总数 → 抛 `RuntimeError` 阻断入库 |
| 失败处理 | 任一页 `is_ok` 为假 → 抛 `RuntimeError`，由主循环捕获并记入 `failures`，不阻断其他接口 |

## 三、只读接口清单

| 接口路径 | 方法 | 请求体 / 参数 | 分页 | 落地文件与用途 |
|---|---|---|---|---|
| `/trade/order/getOperatorOrderPageListNew` | `POST` | `{"startTime", "endTime", "dateType": 1}` | `pageNo`/`pageSize=200` | `orders.csv`（订单头）；明细列表 `supplierOrderDtlRespVOList` 展开为 `order_items.csv` |
| `/trade/after/list` | `POST` | `{"startDate", "endDate"}` | 同上 | `after_orders.csv`（售后单；**必须 POST，GET 返回 500**） |
| `/product/spu/list` | `GET` | — | `pageSize=500` | `products.csv`（SPU：`spuId`、`spuNo`、`spuName`、`catgoryId`、`brandId`、`costPrice`、`stock`） |
| `/product/sku/list` | `GET` | — | `pageSize=500` | `skus.csv`（SKU：`skuId`、`spuId`、`barcode`、`stock`、`costPrice`） |
| `/product/price/list` | `GET` | — | `pageSize=500` | `price_policies.csv`（价目表：`salePrice1..10`、`midSalePrice1..10`、`largeSalePrice1..10`、`costPrice`、`midCostPrice`、`largeCostPrice`） |
| `/trade/order/getBranchDebtSummaryWithPagination` | `POST` | `{"startDate", "endDate", "dateType": 1}` | `pageSize=200` | `debt_summary.csv`（门店欠款汇总：`branchId`、`debtOrderCount`、`totalDebtAmount`） |
| `/trade/order/getDebtDetailsByBranchId` | `POST` | 同上 + `branchId` | `pageSize=200` | `debt_details.csv`（按汇总行逐门店拉取，附加 `debtBranchName`、`debtTotalAmountByBranch`、`debtOrderCountByBranch`） |
| `/member/branch/getBranchDropdownPage` | `GET` | — | `pageSize=500` | `branches.csv`（门店：`branchId`、`branchNo`、`branchName`、`areaId`、`colonelId`、`channelId`） |
| `/member/colonel/list?isPage=1` | `GET` | `isPage=1` | `pageNo`/`pageSize` | `colonels.csv`（业务员：`colonelId`、`colonelName`、`areaId`、`areaName`） |
| `/system/supplier/getSupplierDropdown` | `GET` | — | `pageSize=500` | `suppliers.csv`（供应商：`supplierId`、`supplierCode`、`supplierName`） |
| `/system/area/getAreaList` | `GET` | — | 不分页，`data` 须为 list | `areas.csv`（区域：`areaId`、`pid`、`areaName`） |
| `/report/homePageController/getCurrentSalesData` | `GET` | `?startDate=&endDate=`（当天） | — | `homepage_summary.json` |
| `/report/homePageController/getHomePagesOrderSalesData` | `GET` | 同上 | — | `homepage_summary.json` |
| `/report/homePageController/getHomePagesBranchChangeData` | `GET` | 同上 | — | `homepage_summary.json` |
| `/report/homePageController/getHomePagesSkuData` | `GET` | 同上 | — | `homepage_summary.json` |
| `/report/homePageController/getHomePagesOrderAfterData` | `GET` | 同上 | — | `homepage_summary.json` |
| `/report/homePageController/getHomePagesItemSalesTop10Data` | `GET` | 同上 | — | `homepage_summary.json` |
| `/report/homePageController/getHomePagesBranchSalesTop10Data` | `GET` | 同上 | — | `homepage_summary.json` |
| `/report/homePageController/getHomePagesColonelSalesTop10Data` | `GET` | 同上 | — | `homepage_summary.json` |
| `/report/homePageController/getHomePagesSupplierSalesTop10Data` | `GET` | 同上 | — | `homepage_summary.json` |

日期范围：`--start-date`/`--end-date` 优先，否则按 `fetch_days`（默认 30）回推；结束缺省为当天。

## 四、标准表映射

| 产出标准表 | 来源 | 核心映射 | 注意事项 |
|---|---|---|---|
| `sales.csv` | `orders` × `supplierOrderDtlRespVOList` + 售后 + 主数据 | `orderNo` → `order_id`；`payTime`/`orderCreateTime`/`createTime` → `order_date`；`branchId`/`branchName` → `store_id`/`store_name`；明细 `skuId`/`barcode`/`spuId` → `sku_id`；`demandNum`/`totalNum`/`signQty` → `quantity`；`demandAmt`/`saleTotalAmt` → `amount`；`colonelId`/`colonelName` → `salesman_id`/`salesman_name` | 单明细订单无明细金额时回落到订单头金额字段；成本价按 SKU → SPU → 价目表顺序取当前值估算 `cost_amount`/`gross_profit`，`data_confidence=current_cost_estimate`；`contact_name`/`contact_tel` 固定留空（PII） |
| 销售退货行 | `after_orders` | 明细级 `afterReturnAmtAfter`/`afterReturnAmt`、`returnQty`/`afterReturnQty` 优先；多明细且无明细级退货时追加一条 `business_attr_name="整单售后退货"`、`bill_from="zksr_b2b_after"` 的整单行；无原单号的售后作为孤儿行追加 | `return_source` 标明 `order_detail` / `after_orders_order_level` / `after_orders` / `unavailable` |
| `inventory.csv` | `skus` + `products` | `skuId`/`barcode` → `sku_id`；`skuName`/`spuName` → `sku_name`；`stock` → `quantity`；`costPrice` → `unit_cost`；`total_value = stock × cost` | 先输出 SKU 行，再补无 SKU 的 SPU 行（按 `spuId`/`spuNo` 去重）；`stock_basis="zksr_product_stock"`、`data_confidence="partial"`；`expiry_date`、`warehouse`、`last_sale_date` 留空 |
| `stores.csv` | `branches` + `colonels` + `areas` | `branchId`/`branchNo` → `store_id`；`branchName` → `store_name`；`areaName` 依次取门店 → 业务员 → 区域；`channelName` → `store_type`；`branchLevel`/`level`/`auditState`/`status` → `tier`；`colonelName` → `salesperson` | 按 `(store_id, store_name)` 去重；`monthly_target` 留空 |

## 五、事实支撑与契约状态

- `b2b_debt_orders`：`debt_summary.csv` + `debt_details.csv` 同时非空才标记 `warning`；边界：只代表 B2B 欠款订单，不等同完整 AR/AP、账龄、回款或核销。欠款使用 `startDate/endDate`，不复用订单的 `startTime/endTime`。
- `b2b_price_policy`：价目表档位含义未确认前不得称为保护价或审批价。
- `estimated_margin_current_cost`：按当前成本价估算，不等同会计毛利或净利。
- `fee_rebate_policy`：固定 `unsupported`，接口未提供费用、返利、扣点事实。
- 契约状态：标准表为空或关键字段全空 → `blocked`；覆盖不完整或有翻页告警 → `warn_limited`；否则 `pass`。非阻断时按事实支撑追加 `b2b_debt_order_analysis`、`b2b_price_policy_analysis`、`estimated_current_cost_margin_analysis` 三个 LLM 作用域。
- 产物：`reports/zksr_standard_summary.json`、`reports/zksr_b2b_contract_check.json`、`summary.json`、`refresh.log`、`.last_refresh`。

## 六、命令行与避坑速查

| 参数 | 说明 |
|---|---|
| `--config` | 配置文件路径，默认 `<DEALER_DATA_DIR>/config.json` |
| `--out-dir` | 产物输出目录 |
| `--start-date` / `--end-date` | 抓取日期范围（`YYYY-MM-DD`） |
| `--dry-run` | 拉取并生成摘要，不写标准 `sales/inventory/stores.csv` |

1. `data_source` 必须为 `zksr_b2b`，且配置须含 `zksr_b2b.username`/`password`；登录失败退出码 2。
2. 单接口失败不阻断其他接口，记入 `failures` 与 `refresh.log`；`orders`、`order_details`、`spu`、`sku`、`branches` 任一失败，或所有标准表为空时退出码 2。
3. `orders.csv` 与 `after_orders.csv` 原始落盘含 `branchAddr`/`branchAddress`/`branchPhone` 等字段，仅限 raw 层，标准表不携带地址与电话。
4. 空表也会原子写入仅含表头的 CSV，避免下游报文件不存在。
