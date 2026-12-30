# 畅捷通好业财（Chanjet HYC，`data_source=chanjet_hyc`）只读接口与取数规范（`API_SPEC.md`）

> 面向啄客AI（商贸Bot）开发者与接入 AI，记录畅捷通好业财的会话获取、接口发现机制、标准表映射与踩坑速查。不含任何真实客户账号、Cookie、密钥或业务明细；登录页与主页地址以源码 `capture_session.py` 的 `DEFAULT_LOGIN_URL` / `DEFAULT_APP_HOME` 为准。

## 一、认证方式：Cookie 会话 + 接口自动发现

好业财**没有固定写死的业务接口清单**，采用「浏览器登录抓会话 → 录下用户点菜单时触发的只读接口 → 配置里选接口」的模式：

1. **会话抓取**（`capture_session.py`）：Python Playwright 在内存中填表，依次尝试本机 `chrome` → `msedge` → 内置 Chromium；密码零 argv，走 `SMB_ERP_PASSWORD` 或 `--stdin-json`。
2. **账号定位**：按 `input[placeholder*="手机号"]` → `*手机` → `*账号` → `*用户名` → `input[type="text"]` 顺序找账号框；密码框 `*密码` → `input[type="password"]`；勾选首个复选框后点「登录」按钮，无按钮则在密码框回车。
3. **人工阶段**：登录后跳转应用主页等 6 秒，再在 `--business-wait`（默认 60 秒）内提示用户**依次点开销售、库存、客户菜单**，期间监听 `xhr/fetch` 响应（最多 300 条，仅主机后缀 `chanjet.com`、HTTPS 且通过 `readonly_guard.is_readonly_request` 的请求）。
4. **成功判据**：cookie 中有 `SESSION` / `ciarest` / `CID` 任一，**或**录到 `/gw/api/v1/user/currentUser` 且状态 200；否则不写配置，退出码 1，提示 `--headed` 重试。
5. **输出配置**：`token_cache/<企业标识>/chanjet_hyc_config.json`（`0600` 原子写入），`data_source="chanjet_hyc"`，节点 `chanjet_hyc` 含 `login_url`、`app_home`、`referer`、`account`、`session.cookies`（map 形式）、`session.storage`、`api_discovery.candidates`、`exports`。`_meta.expires_at` 为**抓取时间 + 12 小时的本地估计**，并非服务端真实过期时间。
6. **自动引导**：无 `playwright` 时用 `uv run --no-project --with playwright python ... --stdin-json` 重跑自身（`SMB_PW_BOOTSTRAPPED=1` 防递归，子进程环境剔除 `SMB_ERP_PASSWORD`）。

### 候选接口生成（`select_api_candidates`）

| 规则 | 说明 |
|---|---|
| 过滤 | 只保留 `status == 200`、URL 含 `/gw/api/v1/`、通过只读校验的请求；按（方法, URL, postData）去重 |
| 命名 | `api_1`、`api_2`…；字段含 `method`、`url`、`body`（原样 postData）、`enabled: true`、`sample_count`、`sample_keys` |
| `record_path` | `_summarize_payload` 递归（最深 5 层）按 `rows`→`records`→`items`→`list`→`data`→`resultdata`→`value`→`Data`→`Rows` 优先级找到首个非空数组，记其点路径 |
| 分类 `kind` | `infer_kind` 对 URL + record_path + 样本键名做关键词计分：`sales`（sale/order/voucher/bill/销售/订单/销货/出库/毛利…）、`inventory`（stock/warehouse/onhand/库存/仓库/现存…）、`stores`（customer/partner/store/客户/门店/往来/会员…）、`products`、`staff`；无命中为 `unknown` |
| 排序截断 | 已知类别在前、样本数多的在前，最多保留 60 个 |
| `exports` | 对 `sales`/`inventory`/`stores` 各选**首个同类且 `sample_count > 0`** 的候选，记录 `enabled`、`endpoint`、`method`、`body`、`record_path`；没找到则 `enabled: false` |

## 二、刷新脚本的请求与拉取（`chanjet_hyc_auto_refresh.py`）

| 项 | 取值 |
|---|---|
| 请求头 | `Cookie`（由 `session.cookies` 拼接，**为空直接报错**）、`Referer`（`referer` → `app_home` → 源码默认）、桌面 Chrome `User-Agent`、`Accept: application/json, text/plain, */*` |
| 请求体 | 候选的 `body` 原样发送，`Content-Type: application/json; charset=utf-8` |
| 安全闸 | `assert_readonly_request(url, method, allowed_hosts=("chanjet.com",), allow_http=False)`，非只读/非白名单直接拒绝 |
| 重试 | `fetch_kit.urlopen_with_retry`（超时 45 秒，HTTP 错误不抛而是返回状态码） |
| 落盘 | 每个候选写 `raw/chanjet_<name>.json`（含 `status`、`url`、`kind`、`payload`、`extract`） |
| 分页 | **不翻页**——只重放抓包时的那一次请求（含抓包时的页码/条数），不会自动补齐后续页 |

- 全部候选无 200 → 日志「没有任何 200 响应」并返回 1，需重新抓会话。
- `kind` 二次推断：候选 `kind` 为 `unknown` 时，`infer_kind_from_payload` 用实际响应的首条记录键名重新计分（仅 sales/inventory/stores 三类）。

## 三、标准表映射

### 来源选择（`collect_business_rows`）

对 `exports.sales` / `exports.inventory` / `exports.stores`：当 `enabled` 且 `endpoint`（或 `source_api`）在本次已拉取结果中，按 `exports.record_path`（为空则回退候选 `extract.record_path`）用 `get_by_path` 取节点，再依次找 `list`/`rows`/`records`/`items`/`data` 数组。`record_path` 支持点分与下标，如 `value.rows[0].list`。

### 字段映射（`first_value` 按序回退，嵌套键为 `a.b` 点路径）

| 标准列 | `sales.csv` | `inventory.csv` | `stores.csv` |
|---|---|---|---|
| 单据/ID | `order_id`: `id`→`orderId`→`billNo`→`billCode`→`voucherCode`→`code` | `sku_id`: `skuId`→`productId`→`inventoryId`→`goodsId`→`code`→`id` | `store_id`: `storeId`→`customerId`→`partnerId`→`customerCode`→`code`→`id` |
| 日期 | `order_date`: `date`→`orderDate`→`billDate`→`voucherDate`→`createTime` | `expiry_date`: `expiryDate`→`expireDate`；`last_sale_date`: `lastSaleDate`→`latestSaleDate` | — |
| 门店 | `store_id`: `storeId`→`customerId`→`partnerId`→`customerCode`；`store_name`: `storeName`→`customerName`→`partnerName`→`customer.name` | — | `store_name`: `storeName`→`customerName`→`partnerName`→`name` |
| 商品 | `sku_id`: `skuId`→`productId`→`inventoryId`→`goodsId`→`productCode`；`sku_name`: `skuName`→`productName`→`inventoryName`→`goodsName` | `sku_name`: 同左 + `name` | — |
| 分类/品牌 | `category`: `category`→`categoryName`→`productCategoryName`；`brand`: `brand`→`brandName` | 同左 | `area`: `area`→`areaName`→`regionName`；`store_type`: `storeType`→`type`→`customerType`→`channelName`；`tier`: `tier`→`level`→`gradeName` |
| 数量/价格 | `quantity`: `quantity`→`qty`→`num`→`baseQuantity`；`unit_price`: `unitPrice`→`price`→`taxPrice`；`cost_price`: `costPrice`→`unitCost` | `quantity`: `quantity`→`stockQty`→`availableQty`→`onHandQty`；`unit_cost`: `unitCost`→`costPrice` | — |
| 金额 | `amount`: `amount`→`totalAmount`→`taxAmount`→`saleAmount`；`cost_amount`: `costAmount`→`totalCost`；`gross_profit`: `grossProfit`→`profit`→`profitAmount` | `total_value`: `totalValue`→`amount`→`stockAmount` | — |
| 仓库/人员 | `salesman_id`: `salesmanId`→`employeeId`；`salesman_name`: `salesmanName`→`employeeName`→`operatorName` | `warehouse`: `warehouse`→`warehouseName`→`stockName` | `salesperson`: `salesmanName`→`ownerName`→`employeeName` |
| 时间列 | `submit_time`: `submitTime`→`createTime`；`approve_time`: `approveTime`→`auditTime` | — | — |
| 退货/差异 | `return_amount`: `returnAmount`→`refundAmount`；`return_quantity`: `returnQuantity`→`refundQuantity`；`sign_diff_amount`/`sign_diff_quantity`: `signDiff*`→`signDifference*` | — | — |
| 来源单号 | `origin_order_no`: `sourceBillNo`→`originOrderNo` | — | — |
| 固定值 | `bill_from="chanjet_hyc"` | — | — |

- **数值不经清洗**：本刷新脚本直接 `str()` 原值（无 `clean_erp_number`），与好帮你/益分销不同。
- 嵌套对象拍平为点路径；数组列序列化为 JSON 字符串。`stores` 按 `(store_id, store_name)` 去重；三类标准表最后均按整行去重。

### 隐私列过滤（写死为空，不落盘）

- `sales.csv`：`contact_name`、`contact_tel`、`deliver_id`、`deliver_name`、`business_attr`、`business_attr_name`、`area_id`、`area_name`、`store_group`、`store_grade`、`settle_method`、`dept_name`、`order_note`、`stock_time`、`sign_time`、`settle_time`、`complete_time`、`delivery_cost`、`promotion_cost` 固定空。
- `inventory.csv`：`avg_daily_sales`、`days_of_stock` 固定空（不推算）；列集无 `stocktake_at`。
- `stores.csv`：`monthly_target` 固定空；只输出 7 个白名单列（地址、电话、联系人等即便接口返回也不进标准表，因 `write_csv` 用 `extrasaction="ignore"`）。

## 四、数据契约检查（`build_contract_check`）

- 阻断：任一标准表为空、**业务原始记录为空**（`business_rows`）、关键字段（`KEY_FIELDS`）全空 → `blocked`，`llm_allowed_scopes=["data_governance_only"]`。
- 警告：关键字段覆盖不完整、dry-run → `warn_limited`（`data_governance`、`limited_sales_inventory_advice`、`confidence_labeled_advice`）。
- 通过：`pass`（`sales_analysis`、`inventory_analysis`、`confidence_labeled_advice` 等）。
- 额外产出 `fact_support` / `metric_support`（`_shared/metric_contract.build_core_fact_support` / `build_metric_support`，`source_system="chanjet_hyc"`），用于下游判定哪些指标可算。
- 口径声明：`exports.sales` 未配置或记录为空时**不得输出经营结论**；未确认盘点前不得声称库存平衡准确。
- 契约版本 `dealer-erp-contract.v1`；产出 `reports/chanjet_hyc_api_summary.json`、`chanjet_hyc_contract_check.json`，`.last_refresh` 写入整份摘要。

## 五、CLI 参数与避坑速查

1. **会话抓取**：`python fetchers/yongyou_haoyecai/capture_session.py --company <企业标识> --phone <登录账号> [--password ...] [--login-url ...] [--app-home ...] [--wait 45] [--business-wait 60] [--headed] [--out ...] [--stdin-json]`。**强烈建议加 `--headed`**并按提示点开销售/库存/客户菜单，否则候选里会缺业务接口。
2. **刷新**：`python fetchers/yongyou_haoyecai/chanjet_hyc_auto_refresh.py [--config ...] [--out-dir ...] [--dry-run]`；`--out-dir` 会整体重定位 `raw/`、`reports/`、`config.json`、`.last_refresh`、日志。
3. **集成入口**：脚本提示语指向 `smb fetch login yongyou-haoyecai`，缺 cookie 或缺业务数据时均要求重新执行该命令并进入对应菜单。
4. **缺业务数据保护**：`sales`/`inventory`/`stores` 任一 `business_rows == 0` → `status="missing_business_data"`，**不写标准 CSV**，非 dry-run 返回 1。
5. **配置校验**：`data_source` 必须严格为 `chanjet_hyc`（不像益分销允许为空），且必须有 `chanjet_hyc.app_home`；`api_discovery.candidates` 为空直接报错。
6. **接口会变**：候选 URL 带网关路径与时间戳参数，服务端升级或会话过期后会集体非 200，唯一处理方式是重新抓会话，不要手工拼 URL。
7. **只重放不翻页**：数据量超过单页时标准表会不完整，需在抓包时把页大小调大或分页点完后多次抓取合并（当前脚本无合并逻辑）。
8. **日志**：`reports/chanjet_hyc_refresh.log`（本脚本无轮转）；CSV 编码 `utf-8-sig`。
