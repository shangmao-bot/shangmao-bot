# 用友畅捷通 T+（`data_source=chanjet_tplus`）只读接口与取数规范（`API_SPEC.md`）

> 面向啄客AI（商贸Bot）开发者与接入 AI，记录畅捷通 T+ 的会话抓取（Plan B 自动巡航）、接口发现、可选直登续 Cookie、标准表映射与踩坑速查。不含任何真实客户域名、IP、账号、Cookie、密钥或业务明细；T+ 为按客户独立部署，首页地址由使用者经 `--app-home` 传入。

## 一、认证方式：Cookie 会话抓取 + 自动巡航发现接口

T+ 是 ASP.NET 老式门户（`/tplus/portal.html` + 大量 iframe + AjaxPro / tplusapi），**没有固定写死的业务接口清单**，取数依赖浏览器登录后录下的只读请求：

### 1. 会话抓取（`capture_session.py`，async Playwright）

1. 浏览器依次尝试本机 `chrome` → `msedge` → 内置 Chromium，视口 1365×900，固定桌面 Chrome UA；密码零 argv，走 `SMB_ERP_PASSWORD`（本工具**无** `--stdin-json`，也无 uv 自动引导，缺 playwright 直接退出 1）。
2. 登录：账号框按 `placeholder*手机号` → `*手机` → `*账号` → `*用户名` → `name*=user` → `name*=account` → `input[type=text]` 填；密码框 `placeholder*密码` → `input[type=password]` → `name*=pass` → `name*=pwd`；点「登录」按钮（`button`/`a`/`input[type=button]`/`input[type=submit]`/兜底 `button`），都没找到则回车；2.5 秒后若存在 `button#yes` 再点一次；等 `--wait`（默认 18 秒）。
3. 若当前 URL 不含 `portal.html`，再跳一次首页等 8 秒。
4. **成功判据**：cookie 含 `ASP.NET_SessionId` / `CID` / `CIC` 任一，**且**最终 URL 含 `portal.html`；否则不写配置、退出码 1。
5. **输出配置**：`token_cache/<公司名>/chanjet_tplus_config.json`（`0600` 原子写入），`data_source="chanjet_tplus"`、`industry="经销商"`、`fetch_days=30`、`refresh_cron="0 7 * * *"`；节点 `chanjet_tplus` 含 `app_home`、`referer`、`account`、`session.cookies`（map）、`session.storage`、`api_discovery.candidates`、`exports`。`_meta.expires_at` 为抓取时间 + 12 小时的本地估计，非服务端真实过期。

### 2. 自动巡航（auto-nav，Plan B 核心改进）

| 菜单 | 相对 `/tplus/` 路径 | 期望类别 | 需点「查询」 |
|---|---|---|---|
| 往来单位档案 | `BAPView/BaseInfoList.aspx?sysId=aa&mId=aa1003&pId=baseInfoList&SourceType=FromMenu` | `stores` | 否（列表页自动加载） |
| 现存量查询 | `BAPView/ReportWithSimpleSearch.aspx?ReportName=ST_CurrentStockRpt` | `inventory` | 是 |
| 销售出库单明细表 | `...ReportWithSimpleSearch.aspx?ReportName=ST_SaleDispatchDetailRpt` | `sales` | 是 |
| 销售出库单统计表 | `...?ReportName=ST_SaleDispatchSumRpt` | `sales` | 是 |
| 销售订单明细表 | `...?ReportName=SA_SaleOrderDetailRpt` | `sales` | 是 |
| 业务员毛利分析 | `...?ReportName=SA_GrossProfitAnalysisRpt` | `sales` | 是 |
| 采购入库单明细表 | `...?ReportName=ST_PurchaseReceiveDetailRpt` | `purchase` | 是 |
| 应收明细账 | `...?ReportName=ARAP_ReceiveAccountDetailRpt` | `receivable` | 是 |
| 应收账龄分析 | `...?ReportName=ARAP_ReceiveAgeAnalysisSumRpt` | `receivable` | 是 |
| 存货档案 | `BAPView/BaseInfoList.aspx?sysId=aa&mId=aa1002&pId=baseInfoList&SourceType=FromMenu` | `products` | 否 |

- **每个菜单单独 `context.new_page()` 开新 tab** 直开 URL（旧版往 portal 注入 iframe 会被 T+ 清掉），加载后关 tab 释放资源。
- 报表类：先等 4 秒，`click_query_in_page` 递归穿透主页与所有 iframe 找「查询/搜索」按钮（`button/a/span:has-text("查询")`、`input[value="查询"]`、`[id$="btnSearch"]`、`[id*="btnQuery"]`、`[onclick*=search|query]` 等 12 种选择器），最多试 3 次（每次间隔 2.5 秒），之后等 `--per-report-wait`（默认 8 秒）让数据返回。
- 列表类：打开即触发 XHR，等 `max(3秒, per-report-wait)`。
- 巡航后再留 `--business-wait`（默认 0）给人工补点；`--no-auto-nav` 关闭巡航只靠人工点菜单。
- 响应监听最多 1200 条 `xhr/fetch`，记录 `referer` 或 frame URL 用于精确分类。

### 3. 候选接口筛选（`select_api_candidates`）

| 规则 | 说明 |
|---|---|
| 基础过滤 | `status == 200`、与 `app_home` **同 netloc**、URL 含 `/tplusapi/` 或 `/ajaxpro/` 或 `/tapi/`、未命中 `NOISE_PATTERNS`、通过只读校验（白名单主机 = `app_home` 主机名，`allow_http=True`） |
| 噪声排除 | `/RefInfo/`、`captions`、`refFields`、`refbaseinfo`、`GetSearchPlan*`、`GetSearchGroupItems`、`GetMsgNotifyList`、`GetTodoJson`、`GetIndicator*`、`GetPublishMenus`、`GetUserSolution`、`GetAccountsByUserLogin`、`GetReportConfig`、`LoadPortalData`、`GetVersionNum`、`Init.InitNavigation`、`GetItem`、portal 自身 `Ufida.T.EAP.Portal.UIP` 等 |
| 加分 `business_score` | 命中 `BUSINESS_HINTS`（`GetReportData`、`ReportApi/GetGridData`、`ReportApi/QueryData`、`GetReport`、`QueryReport`、`BAPView/Service`、`ReportData`、`GridData`、`ListData`、`GetDataList`、`QueryDataList`、`PartnerList`、`BaseInfoList`、`SaleDispatch`、`SaleOrder`、`PurchaseReceive`、`CurrentStock`、`ReceiveAccount`、`ReceiveAge`、`GrossProfit`）每个 +2；URL 含 `/tapi/v1/` +1；含 `ReportName=` +1 |
| 分类 `kind` | **优先用 referer/frame URL**（`infer_kind_from_referer`：`currentstock`/`stockrpt`/`现存`/`/aa1023`→inventory；`saledispatch`/`saleorder`/`grossprofit`/`salesrpt`→sales；`purchasereceive`/`purchaserpt`→purchase；`receiveaccount`/`receiveage`/`arap_`→receivable；`BaseInfoList`+`aa1003`→stores、+`aa1002`→products；`partnerlist`→stores），否则用 URL/record_path/样本键名关键词计分兜底 |
| 命名 | `api_<序号>_<URL 末段去符号截 40>` |
| 排序截断 | 已知 `kind` 优先 → `business_score` 高优先 → `sample_count` 多优先，最多 100 个 |
| `record_path` | `find_record_sample` 递归（≤5 层）按 `rows`→`records`→`items`→`list`→`data`→`resultdata`→`value`→`Data`→`Rows` 找首个非空数组 |
| `exports` | 对 `sales`/`inventory`/`stores`/`products`/`purchase`/`receivable` 六类，优先选同 `kind` 且 `sample_count>0` 且 `business_score>0` 的首个，兜底只要同 `kind` 有样本；记录 `endpoint`、`method`、`url`、`body`、`record_path`、`sample_count`、`sample_keys` |

## 二、刷新脚本的请求与续期（`chanjet_tplus_auto_refresh.py`）

| 项 | 取值 |
|---|---|
| 配置校验 | `data_source` 必须严格为 `chanjet_tplus`；必须有 `chanjet_tplus.app_home`；`session.cookies` 为空直接报错 |
| 主机白名单 | 运行时把 `app_home` 的主机名设为唯一允许主机（`_ALLOWED_TPLUS_HOSTS`），`allow_http=True`（T+ 常为内网/HTTP 部署）；`assert_readonly_request` 逐请求校验 |
| 请求头 | `Cookie`（基础 cookie 与直登新 cookie 合并）、`Referer`（`referer` → `app_home`）、桌面 Chrome UA、`Accept: application/json, text/plain, */*`；若 `identity.x_session_id_bearer` 存在且 `_meta.jwt_expiry` 未过期则加 `Authorization` |
| Content-Type | URL 含 `/tplusapi/list/` 时 `text/json`，否则 `application/json; charset=utf-8` |
| 响应处理 | 魔数 `1f 8b` 自动 gzip 解压；非 JSON 包成 `{"_raw_text": ...}`；超时 45 秒，`fetch_kit.urlopen_with_retry` 重试 |
| 落盘 | 每个候选写 `raw/chanjet_tplus_<name>.json`（`status`、`url`、`kind`、`payload`）；若响应可解析出菜单树另写 `raw/chanjet_tplus_menu.json` 与 `reports/chanjet_tplus_menu_summary.txt` |
| 分页 | **不翻页**，只重放抓包时那一次请求（含当时页码/条数） |

### 直登续 Cookie（`refresh_login_cookies`，可选）

- 仅当候选里能凑齐 `LoginManager` 接口的 `GetAccountsByUserLogin`、`ValidCloudUser`、`CheckAuthCode`、`ReLoginIn` 四个请求模板（从 URL `?method=` 与 body 提取，或 `node.direct_login.templates`）时才执行，否则返回 `{}` 沿用旧 cookie。
- 流程：GET `/tplus/view/login.html` 拿初始 cookie → 依次调 `GetLoginInit`、`GetVersionType`、`IsLoadCheckCode`、`HasDemoAccount`、`GetLoginCompanyNameandAQD` → `GetCurentV` → `GetAccountsByUserLogin` 取 `value[0][3]` 作账套 `authCode` → `ValidCloudUser` → `CheckAuthCode`（写入 `authCode` 与业务日期 `rdpYear/rdpMonth/rdpDate`）；报「已登录」则调 `ReLoginIn`，其他错误抛出。
- 端点：`/tplus/ajaxpro/Ufida.T.SM.Login.UIP.LoginManager,Ufida.T.SM.Login.UIP.ashx?method=<方法>`，`X-Requested-With: XMLHttpRequest`，`Referer: <base>/tplus/view/login.html`。
- 结果 cookie 额外补 `AIPortal_Res_Account`（取自 `identity`）与 `HOST=null`，与基础 cookie 合并（新值覆盖）。

## 三、标准表映射

### 来源选择（`collect_business_rows`）

对 `exports.sales` / `inventory` / `stores`：`enabled` 且 `endpoint`（或 `source_api`）在本次结果中时，按 `exports.record_path`（回退候选 `extract.record_path`）用 `get_by_path` 取节点，再由 `pick_rows` 解析：**先识别 T+ 报表特有的 `columns`+`Rows` 二维数组**（按列名 zip 成字典，列名中的 `.` 换成 `_`），否则依次找 `list`/`rows`/`records`/`items`/`data`/`resultdata`/`value` 数组。`record_path` 支持点分与下标。

### 业务日期重试（仅 sales / inventory）

两类任一 `business_rows == 0` 时，按 1 到 `min(fetch_days, 7)` 天逐日回拨「业务日期」重新直登并重放对应 exports 接口，两类都有数据即停。契约声明：**该重试只用于补齐空数据，不代表完整历史回补**。

### 字段映射（`first_value` 按序回退；T+ 报表列名形如 `SaleDelivery_Customer_Name`）

| 标准列 | `sales.csv` | `inventory.csv` | `stores.csv` |
|---|---|---|---|
| ID | `order_id`: `id`→`orderId`→`billNo`→`Code`→`VoucherCode`→`VoucherNo`→`RDRecord_Code`→`RDRecord_Code1`→`SaleDelivery_Code`→`SaleOrder_Code` | `sku_id`: `inventoryId`→`Inventory.ID`→`Inventory.Code`→`Inventory_id`→`Inventory_Code`→`skuId`→`productId`→`Code`/`code`→`id` | `store_id`: `customerId`→`Customer.ID`→`partnerId`→`storeId`→`Value`→`Code`/`code`→`id` |
| 名称 | `store_name`: `customerName`→`Customer.Name`→`storeName`→`partnerName`→`RDRecord_Partner_PartnerAbbName`→`SaleDelivery_Customer_Name`→`SaleDelivery_Customer_PartnerAbbName`→`SaleOrder_Customer_Name`；`sku_name`: `inventoryName`→`Inventory.Name`→`Inventory_Name`→`skuName`→`productName` | `sku_name`: `inventoryName`→`Inventory.Name`→`Inventory_Name`→`skuName`→`productName`→`Name`/`name` | `store_name`: `customerName`→`Customer.Name`→`partnerName`→`storeName`→`Text`→`Name`/`name` |
| 门店 ID | `store_id`: `customerId`→`Customer.ID`→`storeId`→`partnerId`→`RDRecord_Partner_id`→`SaleDelivery_Customer_Code`→`SaleOrder_Customer_Code` | — | — |
| 日期 | `order_date`: `date`→`orderDate`→`voucherDate`→`VoucherDate`→`createTime`/`CreateTime`→`RDRecord_VoucherDate`→`SaleDelivery_VoucherDate`→`SaleOrder_VoucherDate` | `expiry_date`: `expiryDate`→`expireDate`；`last_sale_date`: `lastSaleDate`→`latestSaleDate` | — |
| 分类/品牌 | `category`: `category`→`categoryName`→`InventoryClass.Name`→`InventoryClass_Name`；`brand`: `brand`→`brandName`→`Brand.Name` | `category` 同左 + `Class.Name`；`brand` 同左 | `area`: `area`→`areaName`→`region`→`Region.Name`；`store_type`: `type`→`storeType`→`customerType`→`PartnerClass.Name`；`tier`: `tier`→`level`→`gradeName`→`Grade.Name` |
| 数量/单价 | `quantity`: `quantity`→`Quantity`→`qty`→`baseQuantity`；`unit_price`: `price`→`unitPrice`→`Price`→`TaxPrice` | `quantity`: `quantity`→`Quantity`→`qty`→`baseQuantity`→`ExistingQuantity`→`AvaliableQuantity`→`AvailableQuantity`→`stockQty`；`unit_cost`: `unitCost`→`costPrice`→`AvgCost`→`Price` | — |
| 金额 | `amount`: `amount`→`totalAmount`→`Amount`→`TaxAmount`，为空则 **`quantity × unit_price`**（6 位小数） | `total_value`: `totalValue`→`amount`→`Amount`→`CostAmount`，为空则 **`Quantity × Price`** | — |
| 成本/毛利 | `cost_price`: `costPrice`→`CostPrice`；`cost_amount`: `costAmount`→`CostAmount`；`gross_profit`: `grossProfit`→`GrossProfit`→`profit` | — | — |
| 人员/仓库 | `salesman_id`: `salesmanId`→`SaleMan.ID`；`salesman_name`: `salesmanName`→`SaleMan.Name`→`operatorName`→`SaleDelivery_Clerk_Name` | `warehouse`: `warehouse`→`warehouseName`→`Warehouse.Name`→`Warehouse_Name`→`Store.Name` | `salesperson`: `salesman`→`salesmanName`→`SaleMan.Name`→`operatorName` |
| 单号/退货 | `origin_order_no`: `sourceBillNo`→`originOrderNo`→`VoucherCode`→`RDRecord_Code`；`return_amount`: `returnAmount`→`ReturnAmount`；`return_quantity`: `returnQuantity`→`ReturnQuantity`；`sign_diff_*`: `signDiff*`→`signDifference*` | — | — |
| 固定值 | `bill_from="chanjet_tplus"` | `avg_daily_sales`、`days_of_stock` 空 | `monthly_target`: `target`→`monthlyTarget`（有则取） |

- **数值不经清洗**：直接 `str()` 原值；仅上述两处乘法用 `float` 计算后 `round(…, 6)`。
- 嵌套对象拍平为点路径；三类标准表均按整行去重。

### 隐私列过滤（写死不输出）

- `sales.csv` 映射**只产出 22 个键**（`order_id`…`bill_from`）；`contact_name`、`contact_tel`、`deliver_id`、`deliver_name`、`business_attr`、`business_attr_name`、`area_id`、`area_name`、`store_group`、`store_grade`、`settle_method`、`dept_name`、`order_note`、各时间列、`delivery_cost`、`promotion_cost` 均未赋值，经 `write_csv(extrasaction="ignore")` 落盘后为空列。
- `stores.csv` 只输出 7 个白名单列（地址、电话、联系人即便接口返回也不进标准表）；`inventory.csv` 无 `stocktake_at`。

## 四、数据契约检查（`build_contract_check`）

- 阻断：任一标准表为空、**业务原始记录为空**、关键字段（`KEY_FIELDS`）全空 → `blocked`，`llm_allowed_scopes=["data_governance_only"]`。
- 警告：关键字段覆盖不完整、dry-run → `warn_limited`（`data_governance`、`limited_sales_inventory_advice`、`confidence_labeled_advice`）；否则 `pass`（`sales_analysis`、`inventory_analysis`、`store_analysis`、`confidence_labeled_advice`）。
- 产出 `fact_support` / `metric_support`（`_shared/metric_contract`，`source_system="chanjet_tplus"`）。
- 口径声明：`exports.sales` 未配置或为空不得输出经营结论；业务日期重试不代表完整历史；未确认盘点前不得声称库存平衡准确。
- 契约版本 `dealer-erp-contract.v1`；产出 `reports/chanjet_tplus_api_summary.json`、`chanjet_tplus_contract_check.json`，`.last_refresh` 写时间戳。

## 五、CLI 参数与避坑速查

1. **会话抓取**：`python fetchers/yonyou_tplus/capture_session.py --company <公司名> --phone <登录账号> --app-home <T+首页> [--password ...] [--wait 18] [--per-report-wait 8] [--business-wait 0] [--headed] [--no-auto-nav] [--out ...]`。**`--app-home` 必填**（源码默认空串），允许 HTTP。遇验证码用 `--headed`。
2. **刷新**：`python fetchers/yonyou_tplus/chanjet_tplus_auto_refresh.py [--config ...] [--out-dir ...] [--dry-run]`；集成入口 `smb fetch login yonyou-tplus`。
3. **缺业务数据保护**：`sales`/`inventory`/`stores` 任一为空 → `status="missing_business_data"`，不写标准 CSV，非 dry-run 直接抛错退出 1（比好业财更严格）。
4. **候选来源两路**：`api_discovery.candidates` + `captured_apis`（后者经 `normalize_captured_api` 归一，按 `name` 去重），只保留 `enabled` 的。
5. **不要注入 iframe**：旧版向 portal 注入 iframe 会被 T+ 清掉，必须新开 tab 直开报表 URL。
6. **辅助接口是噪声**：`RefInfo`、`captions`、`GetSearchPlan`、首页指标卡、移动报表、用户向导等返回的也是 200 JSON，必须靠 `NOISE_PATTERNS` 排除，否则会误选为业务接口。
7. **只重放不翻页**：报表默认只返回首页数据，大数据量需抓包时调大页大小或分页点完，当前脚本无合并逻辑。
8. **直登依赖模板**：`refresh_login_cookies` 需要抓包时录到完整 `LoginManager` 四个方法的 body；缺任一即静默跳过续期，Cookie 过期后需重抓会话。
9. **日志**：`reports/chanjet_tplus_refresh.log`（无轮转）；CSV 编码 `utf-8-sig`。
