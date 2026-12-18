# 好帮你 D 系列（浙江奋德软件 ERP）只读接口与取数规范（`API_SPEC.md`）

> 本文档面向啄客AI（商贸Bot）开发者与接入 AI（WorkBuddy / Claude / Codex），记录「好帮你 D 系列」的鉴权协议、防重放签名算法、只读业务接口路径、9 表标准字段映射与踩坑速查。不含任何真实客户域名、IP、账号或业务明细。

## 一、认证与请求防重放签名协议

好帮你 D 系列为 Vue 2 + Element UI 前后端分离架构，**无图形滑块验证码**，可直接通过纯 Python 标准库直连认证与分页查询：

1. **登录接口**：`PUT /api/auth/login`
   - `Content-Type`: `application/x-www-form-urlencoded;charset=UTF-8`
   - 表单字段：
     - `username`: 经销商登录账号
     - `password`: 密码的 40 位小写十六进制 `SHA-1`（等价前端 `CryptoJS.SHA1(password).toString()`）
     - `deviceId`: 32 位稳定设备指纹（本机生成）
   - 防重放请求头：
     - `timestamp`: 当前 Unix 秒级整数
     - `nonce`: `md5(JSON.stringify(form_body_str) + "" + "/api/auth/login" + String(Math.floor(timestamp / 3)))`
   - 返回：`{"flag": true, "data": {"token": "...", "refreshToken": "..."}}`
2. **获取当前用户标识**：`GET /api/platform/system/accounts/userInfo`
   - 请求头：`Authorization: <token>`
   - 返回：`userId`、`tenantId`、`dateline` 等（**后续所有 `POST` 签名必须拼接 `userId`**）。
3. **只读业务查询签名（所有 `POST .../search`）**：
   - `Content-Type`: `application/json;charset=UTF-8`
   - Body 序列化必须紧凑无空格（`json.dumps(payload, ensure_ascii=False, separators=(",", ":"))`）
   - `timestamp`: 当前 Unix 秒级整数
   - `nonce`: `md5(body_json + userId + url_path + String(Math.floor(timestamp / 60)))`
   - `Authorization`: `<token>`
4. **令牌自动续期**：
   - 当接口返回 `code == -15001` / `901` / `903` 或 HTTP `401` 时，自动调用 `PUT /api/auth/refresh`（`refresh_token=<rt>`），若失败则自动重登一次。

## 二、已验证只读业务接口清单（全部通过 `readonly_guard` 校验）

| 产出标准表 | 接口路径 | 方法 | 分页与切片 | 核心口径与注意事项 |
|---|---|---|---|---|
| `sales.csv` | `/api/invoicing/report/salesFlowReport/search` | `POST` | `page`/`rows=200`，初始 **7 天切段 + 超页/超时自动二分（7天→3天→1天）** | `salesFlowBillType`: `1`=发货单、`2`=直退退货、`3`=售后退货、`4`=折扣单（负金额冲减）；过滤无 `businessDate`/`goodsCode` 的单据小计行及期初/核销行；`unitNum * taxPrice == taxAmount`、`unitNum * costTaxPrice == costTaxAmount` 精确到基本单位；严禁写入 `linkman`/`linkmanPhone`/`addr` |
| 销售守恒对照 | `/api/invoicing/report/salesReport/search` | `POST` | `rows=1` 取 `summary` | 对比 `salesFlowReport` 净额与 `salesReport.summary.salesAmount`，记录守恒比值（不写任何 PII） |
| `inventory.csv` | `/api/invoicing/report/StorageStatisticsReport/search` | `POST` | `page`/`rows=200` | **必须传 `groupCols: []`、`goodsStatusList: ["0","1","2"]`、`isSave: 0`**（缺 `groupCols` 会返回空）；`existingNum`=实物库存、`usableNum`=可售库存、`costPrice`/`costAmount`=移动平均含税成本；显式 `0` 库存原样保留 |
| 效期补充（可选） | `/api/invoicing/report/shelfLifeAlertReport/search`<br>`/api/invoicing/storage/stockBatch/search` | `POST` | `page`/`rows=200` | 仅取 `existingNum > 0` 且含合法 `deadlineDate` 批次的最早到期日合并到主库存行；未启用保质期管理时留空不编造 |
| `stores.csv` | `/api/basisfiles/customer/info/search` | `POST` | `page`/`rows=200` | 提取 `code`、`name`、`salesAreaName`、`customerCategoryName`/`customerType`、`creditRating`、`salesUserName`；严格跳过地址、联系人、电话、税号、银行账号 |
| 商品单位补全 | `/api/basisfiles/goods/goodsInfo/search` | `POST` | `page`/`rows=200` | 为库存与销售行补全 `unitName`、`goodsCategoryName`、`brandName` |
| `receivables.csv` | `/api/invoicing/report/customerReceivableReport/search`<br>可选：`/api/invoicing/report/customerReceivableBillReport/search`<br>可选：`/api/invoicing/report/customerReceivableAnalysis/search`<br>可选：`/api/invoicing/report/reportPaymentdaysSet/search` | `POST` | `page`/`rows=200` | 保留 `receivableEndAmount` 正负号（正=客户欠款，负=客户预收），输出 `snapshot_scope="full"` 及自然账龄/合同逾期全列：优先用逐单未核销明细精确算 0-30/31-60/61-90/91+ 账龄与 1-30/31-60/61+ 逾期；其次按 `reportPaymentdaysSet` 严格无跨档对齐（若跨界桶如“超过31天”非零或总和与余额有分差，立即失败闭合留空，绝不造假） |
| `payables.csv` | `/api/invoicing/report/supplierPayableReport/search`<br>`/api/invoicing/report/supplierPayableDueReport/search`<br>可选：`/api/invoicing/report/supplierPayableBillReport/search` | `POST` | `page`/`rows=200` | `balance` 取净应付（`payableAmount`，即应付减余额）；仅当 `gross_payable - prepayment == balance` 精确到分时写入毛应付和预付款；到期五档仅在逐单到期日精确求和等于 `payable`，或 `apDue` 显式核实 `normalAmount == 0 && overDueAmount == payable` 时输出（其余情况留空 `maturity_source=missing`，绝不臆造 0 元到期桶） |
| `payments.csv` | `/api/invoicing/receivable/collectionOrders/search` | `POST` | `billType="1"`，自适应二分切段 | 剔除草稿/作废/删除状态（`-2/-1/2/5/6`），正向客户收款落 `income`，账户取 `bankName`/`collectionTypeName` |
| `purchases.csv` | `/api/invoicing/report/purchaseArrivalFlowReport/search` | `POST` | 自适应二分切段 | `billType=1` 为采购进货单、`billType=2` 为采购退货验收单（拆入 `return_quantity`/`return_amount`）；剔除小计行与 `billType=3` 期初行 |
| `fees.csv` | `/api/fee/report/allFeeDetailReport/search` | `POST` | 自适应二分切段 | 过滤 0 金额行，以纯内容 SHA-1 生成 `line_no`（零行序依赖） |
| `inventory_moves.csv` | `/api/invoicing/report/storageProfitAndLossReport/search` | `POST` | `sendTypeList=["3"], enterTypeList=["3"]`，自适应二分切段 | 盘盈盘亏/仓库盈亏报表：`unitNum > 0` 映射 `move_kind=adjust, direction=gain`（盘盈），`unitNum < 0` 映射 `direction=loss`（盘亏），`quantity` 取绝对值，`cost_amount` 取 `abs(amount)`，纯内容哈希生成幂等 `doc_no`/`line_no` |

## 三、常见部署与避坑速查

1. **为什么不用 `/api/report/...` 路径？** 部分好帮你独立部署未开启跨账套 `report` 微服务（调用返回 HTTP `503`），而 `/api/invoicing/report/...`、`/api/basisfiles/...`、`/api/fee/report/...` 属于核心进销存服务，全版本通用。
2. **必须传 `groupCols: []`**：`/api/invoicing/report/StorageStatisticsReport/search` 省略 `groupCols` 时服务端会返回 0 行；按默认 `groupCols: []` 才返回分仓分商品实时库存明细。
3. **单据小计行过滤**：`salesFlowReport` 与 `purchaseArrivalFlowReport` 列表内可能混入无 `id`、无 `businessDate`、无 `goodsCode` 的单据小计行，必须在抓取层剔除，否则会导致重复累账或触发下游 `skipped_bad_sales`。
4. **长历史防截断与断点续拉（90 天 / 365 天 / 730 天）**：所有按日期切段的接口内置超页/超时自适应二分（默认 7 天 → 3 天 → 1 天，支持 `--chunk-days` / `--max-pages` 调参）与 `--resume` 断点续拉（`0600` 原子缓存、剥离 PII 与凭据、跑完自动清理）。
5. **独立运行 vs 啄客AI 集成运行**：
   - 啄客AI / WorkBuddy 一键入库：`uv run smb fetch run haobangni --tenant default --host <好帮你地址> --days 90`
   - 经销商独立拉取标准 CSV：`python3 fetchers/haobangni/haobangni_auto_refresh.py --days 90 --resume`（终端交互无回显输入账号密码）
