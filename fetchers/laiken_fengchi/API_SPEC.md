# 来肯蜂翅（fengchi360.com）只读接口与取数规范（`API_SPEC.md`）

> 本文档面向啄客AI（商贸Bot）开发者与接入 AI，依据 `fetchers/laiken_fengchi/capture_session.py` 与 `fengchi_auto_refresh.py` 源码整理，记录鉴权协议、只读请求规则、样本重放机制、标准表映射与避坑速查。不含任何真实客户账号、密钥或业务明细。

## 一、认证与会话抓取协议（`capture_session.py`）

来肯蜂翅为 SaaS 多租户系统，登录走统一 Passport 域，业务数据走独立稳定版域，两者靠 Cookie 中的会话凭据关联：

1. **预热登录页**：`GET <PASSPORT_HOST>/account/logon`（非致命，失败仅告警继续）
2. **登录接口**：`POST <PASSPORT_HOST>/account/Auth`
   - `Content-Type`: `application/x-www-form-urlencoded; charset=UTF-8`
   - 请求头：`X-Requested-With: XMLHttpRequest`、`Referer: <PASSPORT_HOST>/account/logon`、`Origin: <PASSPORT_HOST>`
   - 表单字段：

   | 字段 | 含义 |
   |---|---|
   | `username` | 蜂翅手机号或操作员账号 |
   | `password` | 明文密码（优先经 `SMB_ERP_PASSWORD` 环境变量传入） |
   | `piccode` / `vcode` | 固定传空串 |
   | `captchaid` | 固定的图形验证码标识常量（`DEFAULT_CAPTCHA_ID`） |
   | `type` | `1`=手机号登录（默认）；`2`=操作员账号 |

   - 返回 JSON：`success`、`msg`/`message`、`needvcode`、`token`、`sign`、`dzurl`、`companydata`、`is_try`
   - `success=false` 时登录失败；`needvcode=true` 表示触发图形/易盾验证码，需人工浏览器登录后再试；返回非 JSON 视为风控
3. **会话凭据来源**：
   - 从 `CookieJar` 收集全部 Cookie，并单独提取关键 Cookie：`tok`、`s`、`ASP.NET_SessionId`、`u_n`、`cookieId`、`fromurl`、`fromhost`、`acw_tc`
   - 若响应体带 `token`/`sign` 而 Cookie 中无 `tok`/`s`，用响应体回填
4. **`dzurl` 解析**：相对路径按 `PASSPORT_HOST` 补全，拆出 `path` 与全部 query 参数；参数中的 `companyid`、`username` 分别落到配置的 `companyid`、`opid`
5. **配置落盘**（`build_config`）：写入 `data_source="fengchi"`、`host`、`passport_host`、`api_base`、`tok`、`sign`、`dzurl`、`key_cookies`、`all_cookies` 等，默认路径 `token_cache/<企业标识>/fengchi_config.json`，经 `write_secure_json` 原子 `0600` 写入，不含明文密码；元数据标注 `tok/sign` 约 14 天有效

## 二、只读请求规则（`fengchi_auto_refresh.py`）

本抓取器**不硬编码任何业务接口路径**，而是重放配置中由人工浏览器会话抓取的 API 样本：

| 环节 | 源码事实 | 注意事项 |
|---|---|---|
| 主机白名单 | `assert_readonly_request(url, method, allowed_hosts=("fengchi360.com",), allow_http=False)` | 仅允许 HTTPS 且域名后缀为 `fengchi360.com`；方法经 `readonly_guard` 校验为只读 |
| 样本来源优先级 | ① `fengchi.api_samples` 列表 → ② `api_call_example`（`fallback_sample`）→ ③ `dzurl`（`dzurl_sample`） | 三者皆空时抛错，提示重新运行 `fetch_fengchi_session_for_customer.py` |
| 请求头 | 复制样本 `headers`，剔除 `host`/`content-length`/`cookie`；默认 `User-Agent: Mozilla/5.0`、`Referer: fengchi.host` | Cookie 由 `cookie_header()` 用 `all_cookies` + `key_cookies` 重建（同名去重，先到先得） |
| 请求体 | 样本 `post_data` 原样 `utf-8` 编码，仅 `POST/PUT/PATCH` 携带 | — |
| 响应限制 | `urlopen_with_retry(..., max_read_bytes=5_000_000, raise_for_http_error=True)` | 单次最多读 5 MB，HTTP 错误直接抛出 |
| `fallback_sample` | 以 `api_call_example.url` 为基址，拼 `query_params`，再加 `tok=<tok>`、`s=<sign>` | query 值含 `{`/`}` 占位符时放弃回退 |
| `dzurl_sample` | 固定 `GET`，`dzurl_absolute` 优先，否则 `host + dzurl` | — |
| URL 脱敏 | `redact_url()` 把 `tok=`、`s=`、`sign=`、`password=` 的值替换为 `***` | 仅用于报告与 raw 落盘 |

## 三、样本解析与标准表映射

- **记录提取**（`collect_records`）：依次在 `data`/`rows`/`list`/`items`/`result`/`records` 键下递归找字典列表。
- **业务类型推断**（`infer_business_type`）：样本显式 `business_type`/`kind` 优先；否则按 URL、`post_data`、`pagename` 与首行字段名的关键词计分（≥2 分才采信），分桶为 `sales`/`inventory`/`stores`/`products`/`staff`/`unknown`；无法识别不得当作销售。
- **字段取值**（`first_value`）：按候选键列表顺序取第一个非空值，大小写不敏感；嵌套字典先 `flatten` 成点号路径。

| 产出标准表 | 来源样本类型 | 核心字段映射（源键 → 标准列） | 注意事项 |
|---|---|---|---|
| `sales.csv` | `sales` | `orderNo`/`billNo`/`billCode` → `order_id`；`customerId`/`customerCode` → `store_id`；`customerName` → `store_name`；`goodsId`/`productId`/`barcode` → `sku_id`；`quantity`/`qty`/`num` → `quantity`；`unitPrice`/`price`/`salePrice` → `unit_price`；`costPrice` → `cost_price`；`amount`/`totalAmount`/`saleAmount` → `amount`；`grossProfit`/`profit` → `gross_profit`；`returnAmount`/`refundAmount` → `return_amount` | `bill_from` 固定 `fengchi`；`contact_name`/`contact_tel`、`deliver_id`、`business_attr`、`area_id`、`store_group`、`dept_name` 固定留空，不从源推断 |
| `inventory.csv` | `inventory` + `products` | `stockQty`/`stock` → `quantity`；`unitCost`/`costPrice` → `unit_cost`；`totalValue`/`stockAmount` → `total_value`；`expiryDate` → `expiry_date`；`warehouseName` → `warehouse` | 商品样本只作为库存候选，不代表真实盘点；`avg_daily_sales`、`days_of_stock`、`last_sale_date` 未由计算填充时留空 |
| `stores.csv` | `stores` | `customerId`/`storeId` → `store_id`；`customerName` → `store_name`；`areaName`/`regionName` → `area`；`customerType` → `store_type`；`gradeName`/`level` → `tier`；`salesmanName` → `salesperson`；`monthlyTarget` → `monthly_target` | 联系人与电话不进入标准输出 |

三表均经 `dedupe_rows` 按 `sort_keys` 的 JSON 去重后以 `utf-8-sig` 写出。

## 四、契约检查与运行方式

1. **契约状态**（`build_contract_check`）：任一标准表为空或关键字段（`KEY_FIELDS`）全空 → `blocked`，仅允许 `data_governance_only`；关键字段覆盖不完整 → `warn_limited`；否则 `pass`。`dry-run` 一律追加告警"不能作为客户正式经营分析依据"。
2. **产物**：`raw/fengchi_api_<n>.json`（脱敏请求 + 响应体）、`raw/fengchi_api_<n>.csv`（扁平化行）、`reports/fengchi_refresh_summary.json`、`reports/fengchi_contract_check.json`。
3. **缺表处理**：`sales`/`inventory`/`stores` 任一为 0 行时 `status=missing_business_data`，**不写标准 CSV** 并抛错，提示重新抓含业务菜单的 `fengchi_config.json`。
4. **命令行**：

| 脚本 | 参数 | 说明 |
|---|---|---|
| `capture_session.py` | `--company`（必填）、`--phone`（必填）、`--password`（默认读 `SMB_ERP_PASSWORD`）、`--type {1,2}`、`--out`、`--no-write` | 缺密码退出码 2；异常信息经 `redact_secrets` 过滤密码后输出 |
| `fengchi_auto_refresh.py` | `--config`、`--out-dir`、`--dry-run`、`--timeout`（默认 30） | 默认读 `DEALER_DATA_DIR/config.json`；`data_source` 非 `fengchi` 或缺 `api_base`/`tok`/`sign` 直接抛错 |

## 五、避坑速查

1. **不要臆造接口路径**：源码没有固定业务接口清单，任何路径都来自客户会话抓取样本；文档与代码都不得出现推测路径。
2. **凭据有效期约 14 天**：过期后需重新运行会话抓取，不要试图在刷新脚本内自动续登。
3. **HTTP 一律拒绝**：`allow_http=False`，即使样本 URL 是 http 也会被 `readonly_guard` 拦截。
4. **类型推断是弱信号**：`inferred` 来源的样本仍需人工确认，`unknown` 桶的行不进入任何标准表。
