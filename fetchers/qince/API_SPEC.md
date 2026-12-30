# 勤策 Qince SFA 只读接口与取数规范（`API_SPEC.md`）

> 依据 `fetchers/qince/qince_agent.py`（Playwright 浏览器代理）与 `fetchers/qince/qince_refresh.py`（确定性刷新与数据合同）整理。记录登录方式、页面/接口路径、分页、输出文件与隐私跳过字段。不含任何真实客户名、密钥、内网 IP；门户地址写作 `<QINCE_BASE>`（`*.qince.com`）。

## 一、登录与凭据

1. **门户地址**：`QINCE_BASE_URL`（默认源码内置公网地址），`qince_refresh.connector_env` 用 `readonly_guard.validate_http_url(base_url, allowed_hosts=("qince.com",), allow_http=False)` 校验，非 HTTPS 或非 `*.qince.com` 直接失败。
2. **凭据来源**（二选一）：
   - 环境变量 `QINCE_TENANT` / `QINCE_USERNAME` / `QINCE_PASSWORD`；
   - macOS Keychain（`security find-generic-password -s connector-qince -a tenant|username|password -w`），由 `configure-keychain --tenant <T> --username <U>` 经 `security -i` 标准输入写入（密码不出现在 argv）。
   - `qince_refresh` 从 `~/.dealer-data/config.json` 的 `qince_sfa` 段读取 `tenant`/`username`/`password`，缺任一或仍为 `<enterprise-account>` 等占位符即报错（`doctor --allow-placeholders` 例外）。
3. **浏览器登录**（`login`）：Chromium 打开门户 → 按 placeholder `企业账号`/`账号`/`密码` 填写 → 点击 `登录` → 等待跳转到 `cloud.region<N>.qince.com`；最终 URL 不含 `qince.com` + `main.html` 即报错（可能需要验证码或二次认证）。随后关闭弹窗（`close` 图片、`我知道了` 版本对话框）。
4. **请求复放**：`capture_response` 捕获页面发出的 `POST` 响应，`replay_post_json` 复用原请求头（剔除 `content-length`/`host`/`cookie`，会话由 Playwright context 携带）覆盖参数后重放；非 2xx 或非 JSON 抛错。

## 二、接口与页面清单

| 用途 | 路径 / 页面 | 方法 | 分页与参数 | 说明 |
|---|---|---|---|---|
| 报表导出 | `<路径>/export*.do`（正则 `/export[A-Za-z0-9_-]*\.do$`） | `POST` | — | 点击报表 iframe 内 `导出` 按钮触发；返回 JSON 需 `success=true`；随后在「任务队列」对话框等待「已完成」+「下载」链接（最长 120s） |
| 下载导出文件 | 任务队列给出的 `href` | `GET` | — | `requests.get(timeout=120)`，空文件报错 |
| 团队日报部门统计 | `/getBlogStatisticsInDept.do` | `POST`（复放） | `empName=""`、`blogType="1"`、`titleStr="日报"`、`startDateStr`/`endDateStr`、`sort=""`、`order=""` | 菜单 报表中心 → 日常工作分析 → 日报报表 |
| 团队日报人员统计 | `/getBlogStatistics.do`（由部门统计 URL 替换得到） | `POST`（复放） | 同上 + `page=1`、`rows=500` | 可用 `QINCE_DEPARTMENT_PREFIX` 按 `full_names` 前缀过滤花名册 |
| 日报正文列表 | `/getBlogListInfo.do` | `POST`（复放） | `blog_types="1"`、`keyword=""`、`request_type="2"`、`data_type="1"`、`page=1..100`、游标 `latest_time` | 菜单 日常办公 → 日报；每页 <20 行或末行时间早于窗口起点即停 |
| 拜访报表 | `/task/getGridData.do` | `POST`（复放） | `visitorIds=""`、`taskType`（默认 `1,2,5,6,7,8`）、`startTime`/`endTime`=业务日、`page=1`、`rows=500` | 菜单 报表中心 → 外勤分析 → 拜访报表；返回 `rows`/`total`/`footer` |
| 直营订单快照 | `references/report-catalog.json` → `page_queries.direct-orders` 配置的菜单/iframe | 页面读取 | 起止时间 `YYYY-MM-DD 00:00`~`23:59`，点击 `data-test-id` 刷新 | 30s 内等待 `共 N 条数据`；仅抓当前页表格（需含表头 `订单号`），不全量翻页 |
| 月度报表导出 | `report-catalog.json` → `profiles`（`daily-dealer-sales`、`monthly-customer-product`、`monthly-employee`） | 导出 | `--period`（日报取 `YYYY-MM`，月报 `--month` 或默认业务日月份） | 菜单路径、页签、筛选、文件名提示均来自 catalog |
| 菜单发现 | 顶部菜单：报表中心/客户管理/订单管理/外勤管理/营销费用/数字营销/日常办公/系统管理 | 页面读取 | — | 读取 `[role="tree"]` 文本落 `raw/qince/catalogs/<day>/catalog-*.json` |

## 三、输出文件与字段

- 原始导出：`raw/qince/<YYYY-MM-DD>/<batch_id>/<文件名>`（xlsx/xls/csv/zip），清单 `reports/qince/manifests/<day>/<batch_id>.json`（含 `sha256`、`headers`、`totals`、`warnings`）。
- 页面查询证据：`raw/qince/queries/<day>/<query_id>.json`。
- 标准表（`standard/qince/`，`utf-8-sig`，原子写入、内容不变不重写）：
  - `customer_product_monthly-<period>.csv`：`period, customer_id, customer_name, sku_id, sku_name, main_quantity, shipment_amount, gift_quantity, gift_amount, source_system, source_file_sha256`（必需表头：客户编码/客户名称/商品编码/商品名称/发货主品数量/发货金额）。
  - `employee_product_monthly-<period>.csv`：`period, department, employee_name, sku_id, sku_name, main_quantity, sales_amount, gift_quantity, gift_amount, source_system, source_file_sha256`（必需：部门/业务员/商品编码/商品名称/销售主品数量/销售金额）。
  - `direct_orders-<date>.csv`：列=页面表头原样，必需 `订单号`；页面不完整（`complete=false`）拒绝标准化。
  - `team_daily-<date>.json` + `visits-<date>.csv`：花名册、选中日报、校验结果；拜访行列为接口原字段。
- 根目录桥接（仅 `monthly-customer-product`）：由月度客户×商品汇总写 `sales.csv`/`stores.csv`，`source_system=qince_sfa`、`data_confidence=monthly_summary`；`inventory.csv` 只写空表头（勤策无实物库存，绝不伪造）。
- 合同报告：`reports/qince_contract_check.json` 与 `reports/qince/batches/<batch_id>.json`，`contract_status` 仅 `warn_limited`/`blocked`，`unsupported_metrics` 固定含 `net_sales`、`gross_profit`、`receivables`、`collections`、`expenses_and_rebates` 等 8 项。

## 四、隐私跳过字段

- 拜访行落盘前剔除 `emp_code`、`mobile`、`phone`。
- 花名册仅保留 `id, name, dept_name, full_names, blog_num, blog_num_commented, blog_num_no_commented, blog_num_supported`。
- 直营订单快照按页面表头原样保存，下游使用前需自行脱敏客户联系方式列。

## 五、CLI 与避坑

```bash
# qince_refresh.py（入口，调用 qince_agent.py）
python3 fetchers/qince/qince_refresh.py doctor [--config <CONFIG>] [--allow-placeholders] [--skip-browser]
python3 fetchers/qince/qince_refresh.py discover [--config] [--data-root]
python3 fetchers/qince/qince_refresh.py refresh --task daily|orders|team-daily-evidence|monthly-customer-product|monthly-employee [--date YYYY-MM-DD] [--month YYYY-MM] [--config] [--data-root]
# qince_agent.py（底层）
python3 fetchers/qince/qince_agent.py doctor | catalog | configure-keychain --tenant <T> --username <U>
python3 fetchers/qince/qince_agent.py discover|daily|orders|team-daily-evidence [--date yesterday|YYYY-MM-DD] [--filter 名称=值] [--output-root] [--headed] [--force]
python3 fetchers/qince/qince_agent.py export --top-menu <菜单> --tree-path <a/b/c> [--tab] [--period] [--filter] [--filename-hint] [--output-root] [--headed]
```

- 默认输出根：`QINCE_OUTPUT_ROOT` 或 `./qince-data`（agent）；`DEALER_DATA_DIR` 或 `~/.dealer-data`（refresh）。
- 默认业务日：CST 昨天；团队日报窗口固定 业务日 18:00 ~ 次日 08:00（左闭右开），未到 08:00 结果标暂定。
- `daily` 默认复用历史成功批次（请求一致且 `sha256` 匹配），`--force` 才重导。
- 退出码：`0` 成功；`2` warning；`1` blocked/异常。子进程超时 360s（doctor 120s）。
- 缺 `playwright`/`requests`/`xlrd`/`openpyxl` 时，仅显式设置 `QINCE_RUNTIME_PYTHON` 才切换解释器。
- 时间输入控件用 `Meta+A` 组合键（面向 macOS），非 mac 环境需注意。
