# 拉卡拉云掌柜只读接口与取数规范（`API_SPEC.md`）

> 依据 `fetchers/lakala/lakala_auto_refresh.py` 整理，记录鉴权协议、只读接口路径、分页规则、输出 CSV 字段与避坑速查。不含任何真实客户名、密钥、内网 IP；门户地址统一写作 `<PORTAL>`。

## 一、认证与请求协议

1. **地址组成**：`portal_url`（配置 `lakala.portal_url`，源码有默认公网门户）记为 `<PORTAL>`；业务 API 基址 `api_base = <PORTAL>/oms`（可用 `lakala.api_base` 覆盖）。
2. **主机白名单**：运行前用 `readonly_guard.validate_http_url(portal_url, allowed_hosts=("lakala.com",), allow_http=False)` 校验，非 `*.lakala.com` 或非 HTTPS 直接失败。
3. **登录接口**：`POST <PORTAL>/auth/connect/token`
   - `Content-Type`: `application/x-www-form-urlencoded`
   - 表单字段：`grant_type=xpassword`、`client_id=B2B_Web`、`client_secret=<源码内置常量>`、`token=<RSA加密串>`
   - `token` 生成：把紧凑 JSON `{"userName":…,"password":…}` 用源码内置 RSA 公钥（2048 位，X.509 SPKI PEM，脚本自行解析 DER 取 modulus/exponent）做 **PKCS#1 v1.5 加密**（`\x00\x02` + 非零随机填充 + `\x00` + 明文），再 Base64；明文过长（填充 < 8 字节）抛错。
   - 返回 `access_token`（JWT）、`refresh_token`。配置了 `lakala.access_token` 且无账号密码时直接复用。
4. **业务请求头**：`Authorization: Bearer <access_token>`、`X-Requested-With: XMLHttpRequest`、`Referer: <PORTAL>/admin/index-lkl.html`、`User-Agent: Mozilla/5.0`。
5. **401 自动重登**：业务请求遇 HTTP 401 且配置了账号密码时，清空 token 重新登录并重试一次（仅一次）。
6. **网络重试**：`urlopen_with_retry`，`NETWORK_RETRIES=3`（实际 max_retries=2），基退避 1.5s，仅对可重试状态码重试。
7. **配置文件**：`~/.dealer-data/config.json`（`DEALER_DATA_DIR` 可改），`data_source` 必须为 `lakala`，需有 `lakala.username` 或 `lakala.access_token`；有 username 无 access_token 时必须带 `password`。

## 二、上下文自动发现（登录后、抓数前）

| 用途 | 接口路径 | 方法 | 参数 | 说明 |
|---|---|---|---|---|
| 用户信息 | `/api/aggregate/user/user-info` | `GET` | `userId` | `userId` 取 `lakala.user_id` 或 JWT `sub`；回填 `locatedAreaId`/`locatedAreaName` 到 `area_id`/`area_name` |
| 用户店铺 | `/api/shop/shop-view/shop-owner/get-shops-by-user` | `GET` | `userId` | 回填 `shop_ids`、`shop_names`、`warehouse_ids`、`warehouse_names` |

`area_id` 或 `shop_ids` 仍为空时直接报错，要求在配置中手工指定。

## 三、只读业务接口清单

| 产出 | 接口路径 | 方法 | 分页/参数 | 口径与注意事项 |
|---|---|---|---|---|
| `sales.csv`（原始 `sales_orders`） | `/api/order/list` | `GET` | `ShopIds`（逗号拼接）、`StartCreateDate`/`EndCreateDate`（`YYYY-MM-DD HH:mm:ss`） | 按订单头分页，标准表按 `salesOrderItems` 展开为商品明细行；金额字段为**分**，统一 `/100` 转元 |
| `inventory.csv` | `/store/api/store/warestore/warestoreitemlist` | `GET` | `QtyType=1`（`positive_inventory_only` 默认 true）、单仓库时加 `WarehouseId` | 批次级库存明细，`stock_basis=lakala_inventory_detail` |
| `stores.csv` | `/api/customer/customer/list` | `GET` | `areaId` | `customerDetails[0]` 仅用于回填 `area` |
| 商品品类（原始） | `/api/tproduct/category/list` | `GET` | `areaId` | 仅落 raw，失败不影响主流程 |
| 品牌（原始） | `/api/tproduct/brand/list` | `GET` | `areaId` | 同上 |
| 商品 SPU/SKU（原始） | `/api/tproduct/product/list` | `GET` | `areaId` | 同上 |
| 店铺（原始） | `/api/shop/list` | `GET` | `areaId` | 同上 |
| 仓库（原始） | `/store/api/store/warehouse/warehouselist` | `GET` | 无 | 同上 |
| 供应商（原始） | `/store/api/store/supplier/list` | `GET` | 无 | 同上 |
| 货主（原始） | `/store/api/store/wareowner/list` | `GET` | 无 | 同上 |
| 销售综合报表 `sales_summary.csv` | `/api/olap/sales-summary/export` | `GET` | `pageSize`（默认 20000）、`pageNumber=0`、`pageIndex=0`、`areaId` | 服务端直接导出 CSV（`Accept: text/csv`），先 `utf-8-sig` 后 `gb18030` 解码；仅非 dry-run 执行，失败只告警 |

## 四、分页规则（`stream_pages`）

- 页码从 **0** 开始，同时传 `pageSize`、`pageNumber`、`pageIndex` 及毫秒时间戳 `_`；值为 `None`/空串的参数不发送。
- 页大小上限：销售 100、其他 100、dry-run 20（可由 `lakala.page_size` 调小）。
- 响应行集依次取 `set` / `data` / `value`；`paging.total` 存在时按 total 收尾，否则按空页/短页收尾。
- 熔断：某页指纹与之前完全重复 → `truncated, reason=duplicate_page`；达到页数上限（默认 `DEFAULT_MAX_PAGES`，或 `sales_max_pages`/`inventory_max_pages`/`stores_max_pages`/`extra_max_pages`）→ `reason=max_pages=N`。页间 `sleep 0.05s`。

## 五、标准 CSV 字段

- `sales.csv`（60 列）：`order_id, order_date, store_id, store_name, sku_id, sku_name, category, brand, quantity, unit_price, cost_price, amount, cost_amount, gross_profit, delivery_cost, promotion_cost, origin_order_no, salesman_id, salesman_name, deliver_id, deliver_name, business_attr, business_attr_name, area_id, area_name, store_group, store_grade, settle_method, bill_from, dept_name, order_note, contact_name, contact_tel, submit_time, approve_time, stock_time, sign_time, settle_time, complete_time, return_amount, return_quantity, sign_diff_amount, sign_diff_quantity, source_system, source_table, account_set, return_source, data_confidence, order_status_code, unit_conversion, sku_code, sale_unit, line_refund_amount, line_refund_quantity, display_amount, net_amount, shop_id`
- `inventory.csv`（23 列）：`sku_id, sku_name, category, brand, quantity, unit_cost, total_value, expiry_date, last_sale_date, avg_daily_sales, days_of_stock, warehouse, stock_basis, stocktake_at, unit_basis, data_confidence, usable_quantity, occupied_quantity, sku_code, unit_conversion, production_date, expiration_days, batch_no`
- `stores.csv`（9 列）：`store_id, store_name, area, store_type, tier, salesperson, monthly_target, customer_code, status`
- 编码 `utf-8-sig`，换行统一替换为空格；先写 `.tmp` 临时文件，**核心三表任一 truncated 时不提交**标准 CSV。

## 六、隐私跳过列（强制留空，不落盘）

- `sales.contact_name` / `sales.contact_tel`：收件人姓名与手机号为 PII，恒为空。
- `stores` 标准表不输出地址、业务员电话、联系电话；归一化中的 `staff_phone`/`contact_phone`/`address` 不在输出列内，`area` 仅在为空时才用省市区街道拼接回填。
- 原始表（`raw/lakala/*_<stamp>.json/.csv`）按接口原样落盘，仅限脱敏/离线环境使用。

## 七、CLI 与避坑速查

```bash
python3 fetchers/lakala/lakala_auto_refresh.py --config <CONFIG.json> --data-dir <输出目录> [--start-date YYYY-MM-DD] [--end-date YYYY-MM-DD] [--dry-run]
```

- 参数仅 5 个：`--config`（默认 `~/.dealer-data/config.json`）、`--data-dir`（默认 `~/.dealer-data`）、`--start-date`、`--end-date`、`--dry-run`。
- 日期窗口：默认 `lakala.fetch_days` / `fetch_days`（默认 30 天）；`--start-date` 补 `00:00:00`，`--end-date` 补 `23:59:59`。
- 退出码：`0` 成功；`1` 异常；`2` 销售/库存/门店任一标准表为空。
- `--dry-run` 每类只抓第 1 页，不写标准 CSV、不导出销售综合报表、不更新 `.last_refresh`。
- 报告：`reports/lakala_refresh_summary.json`、`reports/lakala_contract_check.json`；契约 `dealer-erp-contract.v1`，状态 `pass` / `warn_limited` / `blocked`，并给出 `llm_allowed_scopes`。
- 行数口径：`sales_orders` 是订单头行数，标准 `sales.csv` 是商品明细行数，二者不相等属正常（见 `sales_expansion_ratio`）。
- 库存效期：优先取显式到期日，否则 `生产日期 + expirationDays`（1~3650 内有效），都没有则留空不编造。
