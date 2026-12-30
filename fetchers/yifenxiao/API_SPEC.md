# 益分销经销商版只读接口与取数规范（`API_SPEC.md`）

> 面向啄客AI（商贸Bot）开发者与接入 AI，记录益分销经销商版的会话获取方式、只读接口清单、标准表映射与踩坑速查。不含任何真实客户域名、账号、密钥或业务明细；门户与接口域名以源码 `capture_session.py` 的 `DEFAULT_LOGIN_URL` / `DEFAULT_API_BASE` 为准，本文不复写。

## 一、认证方式：浏览器会话抓取（无纯接口登录）

益分销不提供可直连的账密登录接口，取数依赖浏览器登录后的会话态：

1. **会话抓取**：`capture_session.py` 用 Python Playwright 在内存中填表登录（依次尝试本机 `chrome` → `msedge` → 内置 Chromium），**密码零 argv**：优先 `SMB_ERP_PASSWORD` 环境变量或 `--stdin-json`（stdin 传 `{"password": ...}`）。
2. **登录后自动巡览**三个业务页（销售订单报表、采购订单明细报表、库存账明细）各等 5 秒，让前端把 token 与业务线写入 `sessionStorage`。
3. **成功判据**：`sessionStorage` 中存在 `token` 或 `WMP_token`；否则不落盘、退出码 1，提示加 `--headed` 人工完成校验后重试。
4. **响应监听**：只记录 `xhr/fetch` 且通过 `readonly_guard.is_readonly_request` 的接口（最多 500 条），写入配置的 `captured_apis` 供排查。
5. **输出配置**：`token_cache/<公司名>/yifenxiao_config.json`（`0600` 原子写入），含 `_meta`（软件名、`jwt_expiry_cst`、`tool`）、`data_source=yifenxiao`、`identity`（来自 `WMP_user_profile`/`mall_profile`：`CompanyId`、`OrgId`、`CompanyName` 等）、`business_lines`（来自 `WMP_getBissniss`）、`session`（`authorization`、`jwt_payload`、`cookies`、`session_storage`）与 `default_headers`。
6. **自动引导**：本机无 `playwright` 时，脚本自动用 `uv run --no-project --with playwright python ... --stdin-json` 重跑自身（置 `SMB_PW_BOOTSTRAPPED=1` 防递归），并清掉子进程环境里的 `SMB_ERP_PASSWORD`。

### 刷新脚本的请求头（`build_headers`）

| 请求头 | 取值来源 / 说明 |
|---|---|
| `Authorization` | `default_headers.authorization` → `session.authorization` → `sessionStorage.token` / `WMP_token`，按顺序回退 |
| `dms-platform` | 默认 `web-kds` |
| `accept-language` | 默认 `c=zh-CN\|uic=zh-CN` |
| `x-requested-with` | 默认 `XMLHttpRequest` |
| `Content-Type` | 有请求体时 `application/json; charset=UTF-8`（紧凑序列化，无空格） |
| `Referer` | `portal_url`（配置节点 → `_meta` → 源码默认） |
| `Cookie` | 由配置 `session.cookies` 拼接；抓取时通常无 cookie，主要靠 token |
| `User-Agent` / `Accept` | 固定桌面 Chrome UA / `application/json, text/plain, */*` |

- **过期校验**：启动时解 JWT payload 的 `exp`，已过期直接抛 `益分销 token 已过期`，不自动续期——需重新运行 `capture_session.py`。
- **主机白名单**：`validate_http_url` / `assert_readonly_request` 均限定厂商 SaaS 域名后缀、仅 HTTPS（`allow_http=False`）。

## 二、只读接口清单（`build_specs`，共 26 个，分页默认 200/页、上限 500 页）

| 名称 | 方法 | 路径 | 用途 / 请求体 | 分页 |
|---|---|---|---|---|
| `permissions_mainmenus` | GET | `/api/sso/permissions/mainmenus` | 必需接口，权限菜单 | 否 |
| `identity_profile` | GET | `/api/sso/identity/profile` | 必需接口，身份 | 否 |
| `business_lines` | GET | `/api/basedata/businessline/getuserbusinesslines` | 必需接口，业务线 | 否 |
| `navigation` | GET | `/api/basedata/navigation` | 导航 | 否 |
| `company` | GET | `/api/basedata/company/{company_id}` | 公司信息，无 id 时为 `/company/0` | 否 |
| `home_customer_statistic` | POST | `/api/analysis/customerstatistic/_search` | `{"BussLineId", "Type": 1}` | 否 |
| `home_sedo_statistic` | POST | `/api/analysis/sedostatistic/_search` | 同上 | 否 |
| `home_sedo_day_statistic` | POST | `/api/analysis/sedodaystatistic/_search` | `{"BussLineId"}` | 否 |
| `distributor_contracts` | POST | `/api/basedata/distributorcontract/lookup?pagesize=200&pagenum=1` | `{"IsValid": null}` → stores | 是 |
| `distributors` | POST | `/api/basedata/distributor/lookup?pagesize=200&pagenum=1` | 同上 → stores | 是 |
| `branches` | POST | `/api/basedata/branch/lookup?pagesize=200&pagenum=1` | 同上 → stores | 是 |
| `customers` | POST | `/api/basedata/customers/lookup?pagesize=200&pagenum=1` | `{}` → stores | 是 |
| `warehouses` / `employees` / `product_lines` / `suppliers` / `businessline_lookup` | POST | `/api/basedata/<名>/lookup?pagesize=200&pagenum=1` | `{}`，仅落 raw | 是 |
| `saleorg_lookup` | POST | `/api/basedata/saleorg/lookup?Pagesize=200&Pagenum=1` | `{}`；注意大小写 `Pagesize` | 是 |
| `customer_channel_types` / `customer_types` / `customer_defined_types` | POST | `/api/basedata/{customerchanneltype\|customertype\|customerdefinedtype}/lookup?pagesize=200&pagenum=1` | `{}`，仅落 raw | 是 |
| `products` | POST | `/api/basedata/product/_search/attribute?pagesize=200&pagenum=1` | `{"productAttributeEnum": 1}` → 库存兜底 | 是 |
| `sale_order_detail` | POST | `/api/analysis/saleordertable/detail/search?pageSize=200&pageNum=1` | `BeginBillDate`/`EndBillDate`，`BillStatuss=["3","4","5","6"]`，`BillTypeIds=[5]`，其余筛选数组留空 → **销售权威主表** | 是 |
| `sale_order_exec_detail` | POST | `/api/analysis/saleordertable/execdetail/search?pageSize=200&pageNum=1` | 请求体同上 → 销售补充 | 是 |
| `transregion_sale_orders` | POST | `/api/sale/transregionsaleorder/pc/_search` | `{"PageSize":200,"PageNum":1,"IsForNotice":false}` → 跨区销售补充 | 是 |
| `purchase_order_detail` | POST | `/api/purchase/order/table/detail?PageSize=200&PageNum=1` | `BeginDoBillDate`/`EndDoBillDate`，`BillTypeIds=[1]`，仅落 raw | 是 |
| `inventory_stock_balance_log` | POST | `/api/inventory/icstockballog/_search?pagesize=200&pagenum=1` | `DoBeginTime`/`DoEndTime`，`UnitType: 1` → **库存优先来源** | 是 |

- **分页细节**：URL 与请求体同时改写页码/页大小（`page_url` / `page_body`，键名大小写自适应）；每页重试 3 次（间隔 1s/2s）；非 200 立即停止；用「本页前 2 条内容」检测重复页防死循环；不足一页即停。
- **落盘**：每个接口写 `raw/yifenxiao/<name>.json`（含 `pages`、`items`、`failures`）、首页样本 `<name>.page1.json`，以及 `reports/yifenxiao_<name>.csv`。

## 三、标准表映射（`sales.csv` / `inventory.csv` / `stores.csv`）

| 标准表 | 来源与规则 |
|---|---|
| `sales.csv` | 以 `sale_order_detail` 为权威主表；`sale_order_exec_detail` 仅在主表为空时整表采用，`transregion_sale_orders` 仅补充主表未出现的 `order_id`，**绝不拼接翻倍**；最后按整行内容去重 |
| `inventory.csv` | 有库存流水时按 `(warehouse, sku_id)` 只保留最新营业日的行；**严禁**与商品主档混拼；仅无流水时才用 `products` 兜底 |
| `stores.csv` | 合并 `customers` + `distributors` + `branches` + `distributor_contracts` 后去重 |

### 关键字段取值顺序（`first(...)` 按序回退）

| 标准列 | 源字段顺序 |
|---|---|
| `order_id` | `BillNo` → `BillId` → `Id` → `OrderNo` → `Code` |
| `order_date` | `BillDate` → `DoBillDate` → `OrderDate` → `CreateTime`（截前 10 位） |
| `store_id` / `store_name` | `CustId`→`CustomerId`→`CustCode`→`CustomerCode`→`DistributorId` / `CustName`→`CustomerName`→`DistributorName`→`BranchName` |
| `sku_id` / `sku_name` | `ProdId`→`ProductId`→`ProdCode`→`ProductCode`→`MaterialCode` / `ProdName`→`ProductName`→`MaterialName`→`ProductFullName` |
| `quantity` / `unit_price` / `amount` | `Qty`→`Quantity`→`MinUnitQty`→`Num` / `Price`→`UnitPrice`→`TaxPrice` / `Amount`→`TaxAmount`→`TotalAmount`→`Money` |
| `cost_price` / `cost_amount` / `gross_profit` | `CostPrice`→`CurrentTruchCost` / `CostAmount` / `GrossProfit`→`Profit` |
| `store_group` / `store_grade` | `ChannelTypeName`→`CustChannelTypeName` / `CustTypeName`→`CustomerTypeName` |
| `settle_method` | `PayTypeName` → `SettleModeName` |
| 时间列 | `submit_time`=`SubmitTime`→`CreateTime`，`approve_time`=`AuditTime`，`stock_time`/`sign_time`/`settle_time`/`complete_time` 同名直取 |
| 库存 `quantity` | `Quantity`→`Qty`→`MinUnitQty`→`UnitTruchQty`→`RealityTruchQty`；`unit_cost`=`CurrentTruchCost`→`CostPrice`→`TruchPrice` |
| 库存 `stocktake_at` | `DoBillDate`→`BillDate`→`StocktakeAt`→`BusinessDate`→`CreateTime`（截前 10 位） |
| `bill_from` | 固定 `yifenxiao` |

### 隐私列过滤（必须遵守）

- `sales.csv` 的 `contact_name`、`contact_tel` **写死为空**，源码注释明确「门店联系人/电话属于 PII，不落标准销售表」。
- `stores.csv` 只输出 `store_id`、`store_name`、`area`、`store_type`、`tier`、`salesperson`、`monthly_target`（固定空）；联系人与电话不进入标准输出。
- `sales.csv` 中 `deliver_id`/`deliver_name` 固定空；库存 `last_sale_date`/`avg_daily_sales`/`days_of_stock` 固定空，不推算不编造。
- 数字统一经 `fetch_kit.clean_erp_number` 清洗：整数去小数点，否则保留 6 位。

## 四、数据契约检查（`build_contract_check`）

- 任一标准表为空或关键字段（`KEY_FIELDS`）全空 → `blocked`；关键字段覆盖不完整 → `warn_limited`；否则 `pass`。
- 三档对应的 `llm_allowed_scopes`：`blocked` 仅 `data_governance_only`；`warn_limited` 为 `data_governance`、`limited_sales_inventory_advice`、`confidence_labeled_advice`；`pass` 为销售/库存/门店分析与 `confidence_labeled_advice`。
- 口径声明写入 `counting_basis`：销售来自订单明细，**未覆盖退货/作废/冲销时不得称为完整净销售**；商品主数据只是库存候选，不代表盘点确认。
- 契约版本 `dealer-erp-contract.v1`；产出 `reports/yifenxiao_api_summary.json` 与 `yifenxiao_contract_check.json`。

## 五、CLI 参数与避坑速查

1. **会话抓取**：`python fetchers/yifenxiao/capture_session.py --company <名> --account <账号> [--password ...] [--login-url ...] [--wait 60] [--business-wait 30] [--headed] [--out ...] [--stdin-json]`；密码推荐走 `SMB_ERP_PASSWORD` 或 `--stdin-json`，避免进 argv。
2. **刷新**：`python fetchers/yifenxiao/yifenxiao_auto_refresh.py [--config ...] [--start-date ...] [--end-date ...] [--fetch-days N] [--full-year] [--dry-run]`；起止日期优先级：`--start-date` > `--full-year`（当年 1 月 1 日）> `--fetch-days`（默认取配置 `fetch_days`，缺省 30 天）。
3. **`--dry-run`**：分页接口只抓第 1 页、不写标准 CSV，摘要会追加「不能作为客户正式经营分析依据」警告。
4. **必需接口失败即中止**：`permissions_mainmenus`、`identity_profile`、`business_lines` 任一有非 200 页就抛错，后续不继续。
5. **配置路径**：默认 `~/.dealer-data/config.json`（可用 `DEALER_DATA_DIR` 覆盖），`data_source` 必须为空或 `yifenxiao` 且含 `yifenxiao` 节点；该文件是多 ERP 共用配置，读取请用同目录 `config_io.load_json_safe`（损坏时备份并报错，禁止用 `{}` 静默覆盖）。
6. **日志**：`reports/yifenxiao_refresh.log`，超过 10MB 轮转、保留 5 份（`config_io.rotate_if_needed`）。
7. **标准 CSV 编码** `utf-8-sig`；标准列在前、额外列追加在后，未知键忽略。
8. **长历史注意**：分页接口整段日期一次查询、无自动日期切段，订单量大时可能触顶 500 页，需要分段时请多次指定 `--start-date/--end-date`。
