# ERP 只读数据拉取、8 表标准契约与 AI 自主适配完全手册

> **目标读者**：所有对接「啄客AI（商贸Bot）」的 AI 助手（WorkBuddy / DeepSeek / Claude Code / Cursor / Codex / OpenClaw）与 ERP 集成开发者。  
> **文档定位**：把“从任意快消经销商 ERP 安全只读拉数 → 写入标准 8 张 CSV → 无损转译进本地 PostgreSQL → 点亮全套驾驶舱”的**完整路径、标准字段、算账不变量与现场破局方法**沉淀为可复用规范，让任何 AI 都能按图索骥完成已有 ERP 扩展或新 ERP 适配，无需反复试错。
>
> - **舟谱云管家（Zhoupu ERP）11 个已验证只读接口与字段逐行规范**：见 [`fetchers/zhoupu/API_SPEC.md`](../fetchers/zhoupu/API_SPEC.md)
> - **好帮你 D 系列（奋德 ERP）只读接口与取数规范**：见 [`fetchers/haobangni/API_SPEC.md`](../fetchers/haobangni/API_SPEC.md)
> - **双汇云商**另用[只读月结工具](双汇云商只读月结.md)。登录后按授权读取报表，离线预检和内存试算均不入库。不适用下方一键接入流程。
> - **11 套内置抓取器成熟度分级与命令速查**：见 [`fetchers/README.md`](../fetchers/README.md)

---

## 一、端到端只读拉数与入库架构

```text
生产 ERP（仅授权只读接口，绝不写库）
   │  ① 鉴权：原生桌面登录窗(--manual) / 老板主动提供只读令牌(--token-stdin) / 管道直连(--creds-stdin)
   │  ② 请求守卫：fetchers/_shared/readonly_guard.py（域名白名单 + 禁写方法 + 禁写动词）
   ▼
fetchers/<erp>/（分页切片拉取 + 整页 SHA-256 防截断 + 优雅降级）
   │  ③ 原子 O_NOFOLLOW 0600 写入 3 张核心 CSV + 至多 5 张扩展 CSV + summary.json
   ▼
$SHANGMAO_HOME/fetched/<erp>/<tenant>/
   ├── sales.csv            （核心 · 销售明细/退货/出库时间链）
   ├── inventory.csv        （核心 · 实时实物库存/可售库存/移动平均成本/最早效期）
   ├── stores.csv           （核心 · 客户/门店档案/片区/专属业务员）
   ├── receivables.csv      （扩展 · 客户应收/预付期末快照）
   ├── payments.csv         （扩展 · 资金收支明细/客户回款/银行到账/手续费）
   ├── purchases.csv        （扩展 · 财务确认采购入库与采购退货）
   ├── fees.csv             （扩展 · 经营支出/客户费用分类汇总）
   ├── inventory_moves.csv  （扩展 · 仓库盘盈/盘亏库存调整）
   └── summary.json         （数据契约检查报告与模块告警透传）
   │  ④ 无损转译：src/shangmao/connectors/adapters/dealer_bundle.py（bundle hash v4）
   ▼
StandardPackage（precheck_package 预检：1 分钱守恒 + 显式行号唯一 + 合法枚举）
   │  ⑤ 事务入库：src/shangmao/ingest/tabular_importer.py（raw_documents 留痕 → std_* 幂等入库）
   ▼
本地 PostgreSQL（全表 FORCE ROW LEVEL SECURITY + 业务员零成本列权限）
   │  ⑥ 确定性 SQL 核算（零 LLM 心算，NULL ≠ 0）
   ▼
11 大经营驾驶舱（/cockpit、/m 手机版、/v2 业财核验、WorkBuddy 只读 MCP）
```

---

### 抓取后的整批订单分析

DeepSeek 是可选的订单分析服务。抓取、导入和原有规则核算在本机完成，不需要模型密钥。导入成功不会自动调用 DeepSeek。要求数据留在本机时，沿用纯本地策略或 `SMB_ZERO_EGRESS=1`，该策略会阻止云端订单分析。

1. 老板或管理员用企业账号登录电脑驾驶舱，在「自有模型」配置并启用本企业的 DeepSeek 官方 API 密钥。选择「DeepSeek 官方」，地址为 `https://api.deepseek.com/v1`，填写密钥，点「保存并启用自有模型」。新配置的问答模型默认为 `deepseek-flash`。旧配置如仍为 `deepseek-chat`，可手动改为 `deepseek-flash`，已保存的密钥留空即可保留。「测试连接」会发起一次可能计费的请求。订单分析无需安装本地模型、购买专家积分或打开智能工具查账。
2. 进入「数据健康 → 整批订单分析 → 选择订单批次」，选定批次和 DeepSeek Flash 或 Pro，点击「预览本批范围与费用」。页面不预选模型。预览在本机执行，费用按[官方价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)的高峰未命中费率估算，实际以本企业的 DeepSeek 账单为准。
3. 核对发送范围和[服务商隐私政策](https://cdn.deepseek.com/policies/zh-CN/deepseek-open-platform-privacy-policy.html)，勾选同意后点击「确认付费并分析本批」。每批单独确认，问答授权不适用于订单外发。

**范围。** 以本机导入时的原始留痕为准，含销售、赠品、销退、采购和采退。单数按留痕单头计，行数按明细计。多行单逐行处理。无明细的单头、作废或待审记录、孤立明细也有结果。单据无法通过导入预检、尚未入库的抓取文件、汇总报表及单独的库存移动不在此列表。重复导入同一包沿用原批次。

分析覆盖所选批次，不受看板日期、门店或挂起筛选影响。模型只看到由已录字段生成的摘要，无法独立证明订单录入正确。

- 仅发送行序号、交易方向与状态、行内匿名代号和收货结算关系，以及数量和金额的正值、负值、零值或缺失标记。单号、原名、具体数值、自由备注和 ERP 凭据不出机。
- 一次确认仅对当前登录会话、所选模型、批次内容及付费账号有效，十分钟内使用一次。每次请求至多 32 项。重复提交同一凭证不会重新调用。已发请求可能计费，遇到超时或部分失败先核对账单。重新预览并再次确认可能重复付费。
- 模型只提供分类、归属和异常复核线索。数量、金额、赠品与单头核对由程序完成。已挂起、缺答或与原单不符的项目可用「只看待复核」查看。结果仅本页显示，不解除挂起，不修改订单，不回写 ERP。

## 二、8 张标准 CSV 契约与驾驶舱解锁映射总表

> **核心原则**：任何 ERP 抓取器（内置或现场新适配）只要按本节列名产出 CSV 到 `DEALER_DATA_DIR`，无需修改下游入库代码，[`dealer_bundle.py`](../src/shangmao/connectors/adapters/dealer_bundle.py) 会自动将其无损转译为 `StandardPackage` 并点亮对应驾驶舱视角。

| 标准文件 | 类型 | 对应 `StandardPackage` 表 | 落库 PostgreSQL 表 | 解锁的驾驶舱板块与关键指标 |
|---|---|---|---|---|
| `sales.csv` | **核心必填** | `sales_orders`、`sales_order_lines`、`returns`、`return_lines`、`deliveries`、`delivery_lines`、`assignments`、`customers`、`products`、`warehouses` | `std_sales_orders`、`std_sales_order_lines`、`std_returns`、`std_return_lines`、`std_deliveries`、`std_delivery_lines`、`std_assignments` | 经营总览（总销/销退/净销/退货率/毛利一）、周度趋势、门店与区域、商品四象限、团队人效、仓配出库与签收履约、预警雷达 |
| `inventory.csv` | **核心必填** | `inventory_snapshots`、`products`、`warehouses` | `std_inventory_snapshots` | 库存与采购（缺货/积压/健康分级、可售库存、移动平均库存总值、**临期预警与过期死货雷达**） |
| `stores.csv` | **核心必填** | `customers`、`assignments` | `std_customers`、`std_assignments` | 门店分级与片区归属、业务员负责门店（支持 RLS 业务员隔离与团队人效） |
| `receivables.csv` | 扩展可选 | `ar_snapshots`、`customers`、`assignments` | `std_ar_snapshots` | 财务与应收（客户期末应收余额、欠款 Top 榜）、V2 资金安全带 |
| `payments.csv` | 扩展可选 | `payments`、`bank_receipts`、`fee_items`（资金手续费） | `std_payments`、`std_bank_receipts`、`std_fee_items` | 财务与应收（期间客户回款总额）、银行到账凭据、资金手续费留痕 |
| `purchases.csv` | 扩展可选 | `purchase_orders`、`purchase_order_lines`、`products`、`warehouses` | `std_purchase_orders`、`std_purchase_order_lines` | 库存与采购（彻底从 `partial` 变为 `ready`：采购批次数、供应商数、净采购额、采购退货冲红） |
| `fees.csv` | 扩展可选 | `fee_items` | `std_fee_items` | 费用与投产（彻底解锁：按费用科目结构分布、费销比，未归属单品者严格单列不强摊） |
| `inventory_moves.csv` | 扩展可选 | `inventory_moves`、`products`、`warehouses` | `std_inventory_moves` | 仓配履约（盘盈笔数、盘亏笔数、库内调整明细追溯） |

---

## 三、8 张标准 CSV 逐列字段字典（精确列名与口径规则）

> 权威列定义代码位于 [`fetchers/_shared/constants.py`](../fetchers/_shared/constants.py)。所有编码类字段（单号、客户编码、货号、条码）一律按**文本**输出以保留前导零；严禁写入联系人姓名、手机号等个人隐私（PII）字段。

### 3.1 `sales.csv`（销售明细与内嵌退货/履约时间链）

| 标准列名 | 必填性 | 口径与注意事项 |
|---|---|---|
| `order_id` / `origin_order_no` | 必填（至少其一） | 业务单据号；`dealer_bundle` 优先取 `origin_order_no`，缺失回退 `order_id`。同一单号多商品行会自动聚合为 1 张单头 + N 条明细行。 |
| `order_date` | **核心必填** | 营业日期 `YYYY-MM-DD`。**缺日期绝不填今天或查询截止日**，必须留空由下游计入 `skipped_bad_sales` 并将该批 `sales_lines` 覆盖度标 `missing`。 |
| `store_id` / `store_name` | 必填 | 客户编码与客户名称。 |
| `sku_id` / `sku_name` | 必填 | 商品编码/ID 与商品名称；建议同步补齐 `category`、`brand`。 |
| `quantity` | 必填 | **基本单位**销售数量（如瓶/袋/盒）。若来源单用负数表示退货，`dealer_bundle` 会自动拆入 `returns` + `return_lines`。 |
| `unit_basis` | 建议必填 | 基本单位名称（如 `瓶`、`袋`、`箱`），缺失时下游按「基本单位」入库并披露，绝不臆造箱规换算。 |
| `unit_price` / `amount` | 必填 | **严格区分显式 0 与缺失**：免费赠品必须写 `"0.00"`（下游记 `is_free_gift=True`）；真正缺单价/缺金额必须留空 `""`（绝不误标赠品）。 |
| `cost_price` / `cost_amount` | 可选（决定毛利） | **仅填基本单位移动平均记账成本**，严禁把整箱进价混入基本单位数量！缺成本必须留空 `""`，下游按营业日覆盖度标 `cost=missing`（毛利标「待核」）。 |
| `return_amount` / `return_quantity` | 可选（决定退货率/净销） | **三态铁律（极其关键）**：若源接口 schema 逐行携带退货字段且该行无退货（如返回 `null` 或 `""`），抓取器须规范为 `"0.00"` / `"0"`，这样下游才判定该日 `returns=complete` 并解锁净销与退货率；若源接口压根不含退货列，必须留空 `""`（标「待核」）。 |
| `order_status` | 建议必填 | `confirmed`（已确认成交）、`pending`（待审/待财务确认，入库 `pending_confirmation` 分列不混成交）、`cancelled`（作废/取消，下游剔除不入账）。 |
| `warehouse` | 建议必填 | 真实出库仓库名（用于拆分多仓出库单 `std_deliveries`）。 |
| `salesman_name` / `area_name` | 建议必填 | 业务员与片区名（自动写入 `std_assignments` 与订单 `route_name`）。 |
| `stock_time` / `sign_time` / `sign_diff_quantity` | 可选（解锁出库履约） | 有 `stock_time` 且 `order_status=confirmed` 时自动按 `(单号, 出库日, 仓库)` 生成 `std_deliveries` + `std_delivery_lines`；有 `sign_time` 且 `sign_diff_quantity` 显式存在（含 `"0"`）时计算 `signed_base_qty = max(0, qty - abs(diff))`，缺差异列绝不臆造 100% 签收。 |
| `contact_name` / `contact_tel` | **强制置空** | 隐私红线：保留列名但值必须为 `""`。 |

### 3.2 `inventory.csv`（实时库存、可售量与批次最早效期）

| 标准列名 | 必填性 | 口径与注意事项 |
|---|---|---|
| `sku_id` / `sku_name` | 必填 | 商品编码与品名（补齐 `category`、`brand`、`unit_basis`）。 |
| `warehouse` | 建议必填 | 仓库名称；下游自动按名称识别 `main`（主仓）/ `van`（车销）/ `damaged`（残次/退货/临期隔离）/ `virtual`（虚拟在途）。 |
| `quantity` | **核心必填** | **实物库存基本单位数量**。显式 `0` 库存保留 `"0"`；绝不拿 `available_quantity` 混充实物库存；若接口无库存返回则只写表头绝不补 `0`。 |
| `available_quantity` | 建议必填 | **可售库存基本单位数量**（解锁库存页 `pending_available == 0`）。缺失留空 `""`（多批次合并时只要任一批缺可售量，合并结果严格回退 `NULL`）。 |
| `unit_cost` / `total_value` | 建议必填 | **仅填移动平均记账成本**，严禁拿参考成本/指导价替代！缺失留空 `""`。 |
| `expiry_date` | 建议必填（解锁临期/死货） | `YYYY-MM-DD`。若 ERP 实时库存汇总不含效期但有批次库存接口，仅取**在库正数量批次（`qty > 0`）的最早到期日**合并到主库存行，既点亮临期/过期预警又不改变移动平均成本总额。 |
| `stocktake_at` | 可选 | 快照日期 `YYYY-MM-DD`；实时库存默认取抓取当日（`date.today()`），绝不用历史销售查询截止日冒充当日盘点。 |

### 3.3 `stores.csv`（客户/门店主档案与业务员归属）

| 标准列名 | 必填性 | 口径与注意事项 |
|---|---|---|
| `store_id` / `store_name` | 必填 | 客户编码与名称。 |
| `area` | 建议必填 | 片区/线路名称（写入 `route_name`）。 |
| `store_type` | 可选 | 业态/分组，自动映射到 `terminal` / `sub_distributor` / `chain_hq` / `walk_in_pool`。 |
| `salesperson` | 建议必填 | 专属业务员（支持顿号/逗号分隔多人，自动生成 `std_assignments`）。 |
| `tier` / `monthly_target` | 可选 | 客户等级与月目标。 |

### 3.4 `receivables.csv`（客户应收期末快照 → `std_ar_snapshots`）

| 标准列名 | 必填性 | 口径与注意事项 |
|---|---|---|
| `snapshot_date` | 必填 | 快照日期 `YYYY-MM-DD`（通常取抓取当日）。 |
| `store_id` / `store_name` | 必填 | 结算客户编码与名称（下游会自动 `_ensure_customer` 并汇总同名客户余额，避免唯一键冲突）。 |
| `balance` | **核心必填** | 期末应收余额（元，保留 2 位小数）。**保留正负号**：正数 = 客户欠款，负数 = 客户预付款/贷方余额。 |
| `begin_balance` / `period_ar` / `period_paid` / `days_since_last_sale` / `salesman_name` / `area_name` | 可选 | 审计留痕与片区/业务员补全字段（会同步记录 `std_assignments`）。 |

### 3.5 `payments.csv`（资金收支明细 → `std_payments` + `std_bank_receipts` + 手续费 `std_fee_items`）

| 标准列名 | 必填性 | 口径与注意事项 |
|---|---|---|
| `doc_no` | 必填 | 资金单据号；若来源缺单号，**严禁用循环行号 `idx` 兜底**，必须用内容 SHA-1 哈希生成稳定单号。 |
| `business_date` / `posted_at` | 必填 | 业务日期 `YYYY-MM-DD` 与精确过账时间 `YYYY-MM-DD HH:MM:SS`。 |
| `bill_type` / `trader_type` | 必填 | 必须剔除期初标记行（如 `INIT`）及作废单；`trader_type == "STORE"`（或客户收款类 `bill_type`）且 `income > 0` 时入 `std_payments` + `std_bank_receipts`。供应商付款、客户退款等非正向收款仅保留原始留痕并计入 `disclosures` 透明披露。 |
| `trader_id` / `trader_name` | 客户收款必填 | 交易对手编码与名称。 |
| `account_name` | 建议必填 | 收款账户名。下游以 `f"{raw_doc}#{sha1(c_name)[:6]}@{sha1(acct_name)[:6]}"` 确定性分键，**同一收款单拆多账户收款（如微信+现金）时跨批/部分重跑 100% 幂等且 1 分钱守恒**。 |
| `income` / `expenditure` / `fee_amount` | 至少一项非零 | 收入、支出、资金手续费（元，2 位小数）。`fee_amount != 0`（含正数扣费与负数冲正）自动归集入 `std_fee_items`（科目 `资金手续费`）。 |

### 3.6 `purchases.csv`（采购入库与退货 → `std_purchase_orders` + `std_purchase_order_lines`）

| 标准列名 | 必填性 | 口径与注意事项 |
|---|---|---|
| `doc_no` | 建议必填 | 采购单号（若为按日汇总接口，使用确定性键 `ZP-PO-{date}-{sha1(supplier\|warehouse)[:8]}` 并由下游披露日批次口径）。 |
| `business_date` | **核心必填** | 采购业务日期 `YYYY-MM-DD`（**严禁把多日区间汇总压到同一天**，否则滑窗重跑必然重复累账！）。 |
| `supplier_name` / `warehouse` | 必填 | 供应商名称与入库仓。 |
| `sku_id` / `sku_name` / `unit_basis` | 必填 | 商品编码、品名与基本单位。 |
| `quantity` / `amount` | 正向采购 | **仅采信已财务确认/已入库口径**，严禁把未审计划量混作已确认采购！下游经 `_pack_trade_fields` 保证 1 分钱守恒（非整除如 `1180.50 / 7` 自动打包为 `trade_qty=1, price=1180.50, base_qty=7`）。 |
| `return_quantity` / `return_amount` | 采购退货 | 非零时自动生成 `is_reversal=True` 的采购退货冲红单（`PORET-{doc_no}`），驾驶舱净采购额自动扣除。 |
| `po_status` | 必填 | 仅 `confirmed` 入账；`cancelled` / `pending` / `draft` 会被下游显式过滤并记入 `disclosures`。 |

### 3.7 `fees.csv`（经营费用支出 → `std_fee_items`）

| 标准列名 | 必填性 | 口径与注意事项 |
|---|---|---|
| `doc_no` / `line_no` | 必填 | 确定性单号与行号（基于日期+单据类型+科目 ID 或内容哈希，禁止行序计数）。 |
| `business_date` | **核心必填** | 费用发生日期 `YYYY-MM-DD`。 |
| `charge_type` | 必填 | 费用科目名称（如 `大店冲差、补差、特价`、`运输费`、`陈列费`）。 |
| `amount` | **核心必填** | 含税费用金额（元，2 位小数，非零；支持负数冲正）。未归属到具体商品的费用严禁强行均摊，下游会在「费用与投产」单列披露。 |
| `bill_type_name` / `no_tax_amount` / `tax_amount` / `counterparty` / `note` | 可选 | 单据类型、未税额、税额、往来方与备注留痕。 |

### 3.8 `inventory_moves.csv`（库存调整异动 → `std_inventory_moves`）

| 标准列名 | 必填性 | 口径与注意事项 |
|---|---|---|
| `doc_no` / `line_no` / `source_doc_no` | 必填 | 确定性单号、行号与源单引用（联合唯一 `UNIQUE(tenant_id, doc_no, line_no)`）。 |
| `business_date` | **核心必填** | 调整日期 `YYYY-MM-DD`。 |
| `move_kind` | 必填 | 合法枚举：`opening` / `purchase_in` / `purchase_return` / `shipment` / `sale_return` / `transfer` / `adjust`（盘盈盘亏固定填 `adjust`）。 |
| `direction` | `adjust` 必填 | `gain`（盘盈）或 `loss`（盘亏）。**数据库硬 CHECK 约束**：`base_qty` 必须恒 `>= 0`，盘盈必须落 `to_warehouse=仓库, from_warehouse=NULL`，盘亏必须落 `from_warehouse=仓库, to_warehouse=NULL`（二者严格互斥）。 |
| `warehouse` / `sku_id` / `sku_name` | 必填 | 仓库名与商品（均须满足数据库外键 `std_warehouses` / `std_products`，下游自动 `_ensure_*`）。 |
| `quantity` | **核心必填** | 调整数量（下游取 `abs(qty)` 确保 `>= 0`）。 |
| `cost_amount` / `reason` | 可选 | 调整成本金额与原因说明（留痕）。 |

---

## 四、从 10 套真实快消/财务 ERP 总结出的 6 大抓数范式（含 8 套传统/云财务系统实战经验）

> **致所有接手未知 ERP 的 AI 助手（尤其是 DeepSeek / WorkBuddy / 轻量级模型）**：中国快消经销商使用的 ERP / 财务 / 进销存软件五花八门（舟谱、管家婆、用友、畅捷通、金蝶、拉卡拉、中科、助航、益分销、勤策、来肯、速达、千方百剂等），但从底层通信与鉴权架构看，**99% 都可以归入下面 6 种已实战验证的范式**。遇到没见过的新系统，**不要从零乱撞，先花 2 分钟判断它属于哪一类范式，再直接抄对应的成熟套路！**

### 4.1 给 AI 的 4 问快速分流决策树（5 分钟锁定抓法）

```text
Q1: 这套 ERP 有浏览器网页版吗？
 ├── 没有（纯 Windows 桌面 C/S 软件、物理隔离内网、老版单机财务）
 │    └── ▶ 直接走【范式六：内网只读导包 / smb connectors 导表桥接】（参考：管家婆 A8）
 └── 有网页版 → 进入 Q2

Q2: 打开网页登录页，登录过程是否带滑块/图形码/扫码/复杂多域 SSO 加密？
 ├── 无强风控（纯账号密码或简单前端 RSA/MD5 加密后 POST 登录）
 │    ├── 响应是 JSON REST API → ▶ 【范式一：纯标准库直连换令牌 + 分页】（参考：拉卡拉、中科 B2B）
 │    └── 响应是 .aspx/.ashx/.do 表单 + XML/HTML → ▶ 【范式三：CookieJar 表单 + XML 解析】（参考：助航 ERP）
 ├── 有滑块/微信扫码强风控（Playwright/自动化打开即报「验证失败」）
 │    └── ▶ 【范式二：系统原生桌面 WebView 亲登拿长效 JWT + 跨 iframe 探针】（参考：舟谱云管家）
 └── 多域 SSO / AjaxPro / 动态加密 / 不同客户报表路径不固定
      └── ▶ 【范式四：两段式“先抓会话+只读样本，再纯标准库静默重放”】（参考：用友 T+、好业财、益分销、来肯蜂翅）

Q3: 登录后点开报表页，Network 里有分页 JSON/XML 明细接口吗？
 ├── 有 → 按 Step 2~5 走只读守卫预筛 + 零 PII 探针 + 写标准 CSV
 └── 没有（明细只能点「导出 Excel」异步下载）
      └── ▶ 【范式五：只读导出任务解析桥接 + 缺口径诚实披露】（参考：勤策 SFA）或走 smb connectors 导表

Q4: 落地顺序（化大为小，先通最小闭环！）
 ├── 第 1 阶段（15 分钟必通）：只抓【近 7 天 sales.csv + 当日 inventory.csv + stores.csv】→ --dry-run → 入库点亮看板
 ├── 第 2 阶段（按需解锁全板块）：依次补 expiry_date/available → receivables → payments → purchases → fees → inventory_moves
 └── 第 3 阶段（历史回补）：按 7 天切段分批回补 30～90 天历史（天然幂等，断了续跑不重算）
```

---

### 4.2 六大实战抓数范式与 11 套已验证系统路径/方法全景表

| 范式 | 适用系统特征 | 典型代表（仓库参考实现） | 鉴权与会话路径 | 核心抓数路径与技术手法 | 必须注意的坑（实战血泪总结） |
|---|---|---|---|---|---|
| **范式一：纯标准库直连 + REST JSON 分页** | 现代云 SaaS / B2B，无强交互滑块，支持接口直登换短期/中期 Bearer Token | **拉卡拉云掌柜**<br>[`lakala_auto_refresh.py`](../fetchers/lakala/lakala_auto_refresh.py)<br>**中科 B2B（zksr）**<br>[`zksr_auto_refresh.py`](../fetchers/zhongke_b2b/zksr_auto_refresh.py)<br>**好帮你 D 系列（奋德 ERP）**<br>[`haobangni_auto_refresh.py`](../fetchers/haobangni/haobangni_auto_refresh.py) | • 拉卡拉：用**纯 Python 标准库实现 ASN.1 DER RSA 公钥加密**登录（零第三方加密库依赖），换取 Bearer Token<br>• 中科 B2B：`POST /auth/login` 换 **12 小时** Token，每次刷新重新登录落盘<br>• 好帮你 D 系列：`PUT /api/auth/login`（密码 SHA-1 + `timestamp`/`nonce` MD5 签名）换 Token + `GET /api/platform/system/accounts/userInfo` 取 `userId` | • **拉卡拉 13 个只读接口**：`/api/order/list`、`/api/olap/sales-summary/export`、`/store/api/store/warestore/warestoreitemlist`、`/store/api/store/warehouse/warehouselist`、`/api/customer/customer/list`、`/api/tproduct/product/list`、`/api/tproduct/brand/list`、`/api/tproduct/category/list`、`/store/api/store/supplier/list` 等<br>• **中科 B2B 10 个只读接口**：`/trade/order/getOperatorOrderPageListNew`、`/trade/after/list`（售后退货）、`/product/sku/list`、`/product/spu/list`、`/product/price/list`、`/member/branch/getBranchDropdownPage`、`/trade/order/getBranchDebtSummaryWithPagination`（客户欠款汇总）、`/trade/order/getDebtDetailsByBranchId`（欠款明细）<br>• **好帮你 D 系列 18 个只读接口（产出 9 张标准表）**：`/api/invoicing/report/salesFlowReport/search`、`StorageStatisticsReport/search`、`customer/info/search`、`customerReceivableReport/search`（+ 可选逐单/账龄分析/账期配置）、`supplierPayableReport/search`（+ 可选逐单到期）、`collectionOrders/search`、`purchaseArrivalFlowReport/search`、`allFeeDetailReport/search`、`storageProfitAndLossReport/search`（盘盈盘亏），内置超页/超时自适应二分切段（7天→3天→1天）与 `--resume` 断点续拉（详见 [`haobangni/API_SPEC.md`](../fetchers/haobangni/API_SPEC.md)） | • 同一个系统里**登录接口与业务接口成功码可能不同**（如中科登录返回 `code=200`，业务返回 `code=0`）<br>• 部分查询列表必须用 `POST`，误用 `GET` 会直接报 500（如 `/trade/after/list`）；好帮你 `POST` 须带 `timestamp` + `md5(compact_json + userId + url + bucket)` 防重放签名<br>• 分页参数可能是 `pageNo/pageSize` 或 `page/rows` + `data.list/total`，且须过滤报表自带的无日期小计行 |
| **范式二：强风控 SaaS + 电脑原生非无痕桌面窗/浏览器抓长效 JWT + 跨 iframe 探针** | 云端 ERP 登录带阿里云滑块/扫码风控，无痕窗/AI 内置浏览器/自动化浏览器会触发反爬报错；内部含微前端/EasyUI 多域名 iframe | **舟谱云管家**<br>[`login_grab_jwt.py`](../fetchers/zhoupu/login_grab_jwt.py)<br>[`import_data.py`](../fetchers/zhoupu/import_data.py)<br>[`API_SPEC.md`](../fetchers/zhoupu/API_SPEC.md) | • **严禁使用无痕模式或 WorkBuddy 等 AI 内置浏览器**！首选已禁用无痕的系统原生非无痕桌面窗 `--manual`（`private_mode=False`，老板亲登+拖滑块后零 F12 自动取 **14 天 JWT**）；若遇风控再兜底切原生 Edge/Chrome/Safari 正常窗口 + `--token-stdin`<br>• Header 带 `Authorization: Bearer`、`cid`、`SaasCid`、`apiversion: 51` | • **跨 iframe 发现接口**：用原生 `WKUserScript(AtDocumentStart, forMainFrameOnly=False)` + `WKScriptMessageHandler` 穿透所有子帧抓只读接口 Schema<br>• **11 个全模块只读接口**：商品档案、销售明细、主实时库存、批次效期库存、客户档案、应收快照、资金收支、采购单索引、逐日采购汇总、支出费用分类、盘盈盘亏调整 | • **绝不用无痕浏览器/AI 内置浏览器或 Playwright 硬刚滑块**，必被风控拦截<br>• 销售/资金明细须 **7 天切段**防深分页超时<br>• 实时库存用**整页 SHA-256 指纹**防前 300 字相同假截断<br>• 批次表参考成本比移动平均成本高 ~3.3%，**绝不混用**，只合最早效期 |
| **范式三：老牌 ASP.NET / WebForm + CookieJar + XML 解析** | 传统自建内网/专线财务与进销存系统（`.aspx`/`.ashx`/`.do`），无 REST JSON，靠表单提交与 Cookie 维持会话，返回 XML 或带前缀文本 | **助航 ERP**<br>[`zhuhang_auto_refresh.py`](../fetchers/zhuhang/zhuhang_auto_refresh.py) | • 纯标准库 `http.cookiejar.CookieJar()` + `HTTPCookieProcessor` 保持会话<br>• 支持企业专属内网地址（`allow_http_host=True`，同时仍阻断云元数据 IP 与非白名单协议） | • 表单只读查询 `/mainc.aspx`（毛利明细表、客户商资料）、`/WebForm/CKGL/KCCX.aspx`（商品库存查询）<br>• 用 `parse_prefix()` 剥离响应自定义头，用标准库 `xml.etree.ElementTree` 提取 `<row>` 节点<br>• 销售毛利表缺品牌字段时，先拉库存表建 `brand_index` 反向补全 | • 老系统编码常见 `gbk`/`gb18030` 或混合 XML 转义，必须做安全解码与清洗<br>• 表单查询参数里常夹带隐藏状态字段（如 `__VIEWSTATE` / 翻页序号），抓包时须原样保留只读查询键 |
| **范式四：复杂财务云两段式“首次抓会话与只读样本 → 日常纯标准库重放”** | 传统大厂财务/进销存云（用友/畅捷通/金蝶云/大品牌分销系统），登录加密复杂、多域 SSO、多层嵌套 iframe，甚至**不同租户的报表 URL 与字段名都可能不同** | **用友 T+ / T+Cloud**<br>[`capture_session.py`](../fetchers/yonyou_tplus/capture_session.py)<br>[`chanjet_tplus_auto_refresh.py`](../fetchers/yonyou_tplus/chanjet_tplus_auto_refresh.py)<br>**用友好业财**<br>[`capture_session.py`](../fetchers/yongyou_haoyecai/capture_session.py)<br>[`chanjet_hyc_auto_refresh.py`](../fetchers/yongyou_haoyecai/chanjet_hyc_auto_refresh.py)<br>**益分销**<br>[`yifenxiao_auto_refresh.py`](../fetchers/yifenxiao/yifenxiao_auto_refresh.py)<br>**来肯蜂翅**<br>[`capture_session.py`](../fetchers/laiken_fengchi/capture_session.py)<br>[`fengchi_auto_refresh.py`](../fetchers/laiken_fengchi/fengchi_auto_refresh.py) | • **绝不硬逆向复杂前端登录加密**！<br>• 首次由可见浏览器登录（或像来肯蜂翅先直登拿 Passport Cookie + `dzurl` 跳转），落盘 `0600` Cookie/JWT + 捕获到的只读 `api_samples` 模板<br>• 用友 T+ 额外支持保留 `login_templates` 做 AjaxPro 静默续期 | • **用友 T+（Plan B 核心技巧）**：① 不注入 iframe（会被 T+ 清掉），改新开 tab 直开报表 URL；② 递归穿透多层 iframe 自动点“查询/搜索”触发报表请求；③ 噪声过滤剔除 `RefInfo`/`captions`/`GetSearchPlan`/`getLogo`，按业务分锁定 `GetReportData`/`ReportApi`/`GetGridData`/`/tplusapi/list/`<br>• **用友好业财**：监听 `/gw/api/v1/` 响应，用 `_summarize_payload()` 递归找最深对象数组路径 `record_path`，再用 `flatten_record()` 展平嵌套 JSON 映射到三表<br>• **益分销**：捕获 SSO JWT+Cookie 后，重放 Elasticsearch 风格 `/api/sale/transregionsaleorder/pc/_search`、`/api/analysis/sedostatistic/_search`、`/api/analysis/customerstatistic/_search`<br>• **来肯蜂翅**：先留存 `raw/*.json` 再由 `api_samples` 通用重放框架按 `infer_business_type()` 自动归类三表 | • **先留原始 `raw/*.json`，再写字段映射，绝不盲猜！**<br>• 重放前必须每条 `api_sample` 过 `assert_readonly_request()`，严防误把“保存筛选方案/导出写库”当只读接口重放<br>• 多层 iframe 的系统（如用友 T+）必须看 `Referer` + 响应数组字段共同判断该接口属于销售、库存还是客户 |
| **范式五：仅提供异步报表导出文件的 SFA / 传统系统** | 系统前端没有逐行分页 JSON 接口，只提供“导出 Excel/CSV”按钮或仅有月度汇总表 | **勤策 SFA**<br>[`qince_refresh.py`](../fetchers/qince/qince_refresh.py)<br>[`qince_agent.py`](../fetchers/qince/qince_agent.py) | • 企业账号 + 用户名 + 密码（RSA/Cookie 会话），经隔离运行环境触发只读导出任务 | • 下载 `.xlsx`/`.xls` 后由 `openpyxl`/`xlrd` 读取并经 `standardize_export()` 桥接为标准 CSV；同步输出 `contract_report` 与 `UNSUPPORTED_METRICS` | • 若系统只有月度汇总、缺库存/退货/成本，**必须显式声明不支持的指标并标「待核」**；稳定生产场景优先直接走 `smb connectors` 导表 |
| **范式六：纯内网 C/S 客户端 / 物理隔离财务软件** | 老牌 Windows 桌面客户端（直连局域网 SQL Server/Access）或财务电脑严禁联网，无 Web API | **管家婆 A8**<br>[`import_guanjia_a8_feed.py`](../fetchers/guanjiapo_a8/import_guanjia_a8_feed.py)<br>（同适用于老金蝶 KIS / 速达 / 用友 U8 内网版） | • **物理隔离、绝不直连生产 ERP 写库**！由内网只读导出脚本（`extract_readonly/` 只读视图/备库）或财务在客户端导出数据包 `.zip`/目录 | • 归一化导入器自动定位根目录、校验 `sales/inventory/stores.csv`（及可选扩展表），强制拦截 Zip 炸弹（≤5000 文件 / ≤500MB）、符号链接与 `../` 路径穿越，自动兼容 `utf-8-sig`/`gb18030` 编码 | • **严禁让 AI 在客户生产数据库上直接跑未知 SQL 或用 `sa` 账号直连**；必须先走 `--dry-run` 体检表头与金额单位 |

---

### 4.3 现场新 ERP 适配 6 步标准化作业流程（SOP）

当低等级模型或任意 AI 现场遇到一套**仓库里尚未内置的新 ERP**（或老系统想多拉应收/采购/费用板块）时，严格按下面 6 步执行，**每一步都有明确的验收标准，绝不跳步**：

#### Step 1：先判断范式，用最省力的合规方式拿只读会话（绝不绕验证码、绝不扫浏览器 Cookie 库）
- 按 4.1 决策树先问老板 2 句话：① 有没有网页版网址？② 登录时有没有滑块/扫码/短信码？
- 无滑块 → 先测纯 Python `urllib.request` 直登（范式一/三）；
- 有滑块/扫码 → **严禁弹出无痕浏览器或 AI 内置浏览器，也绝不连弹多次窗！** 首选拉起独立非无痕原生 Edge/Chrome 窗口 + 本机回环 CDP（`--manual`，零 F12 且绝不扫日常浏览器 Cookie 库，不可用时自动回退一次原生 WebView 20 秒白屏熔断）；一旦受阻**立即熔断**请老板用电脑原生默认正常浏览器（Edge/Chrome/Safari 正常窗口）登录并复制 `Copy as cURL (cmd/bash)` / `copy(document.cookie)` / `authorization` 走 `--token-stdin`（全支持），或直接走 `smb connectors` 免登录导表；
- 复杂财务云（用友/金蝶/畅捷通等）→ 走范式四两段式，不要浪费时间去逆向混淆 JS！

#### Step 2：抓包定位真正的只读业务接口（去噪 + 穿 iframe + 零 PII 落盘）
- **穿透嵌套 iframe**：老牌 ERP 90% 用 EasyUI / iframe 嵌套报表页；在 macOS `WKWebView` 下必须用 `WKUserScript(AtDocumentStart, forMainFrameOnly=False)` + `WKScriptMessageHandler`，或在浏览器 DevTools Network 勾选 `Preserve log` 筛选 `Fetch/XHR` 并手动点一遍「查询」按钮；
- **排除噪声接口**：跳过菜单树、字典下拉、表头配置、页脚统计、保存筛选方案（如 `RefInfo`、`captions`、`GetSearchPlan`、`tab-count`、`getLogo`、`menu`），只保留**响应里包含多条业务行数组（`records`/`rows`/`list`/`data`）**的只读查询端点；
- **零 PII 落盘原则**：接口探查脚本**只记录 URL、Method、请求体键名、响应行键名、总条数、枚举值分布**，严禁把真实客户名、品名、金额、电话或 Token 写进分析文件或聊天记录。

#### Step 3：只读守卫预筛（100% 阻断写接口）
对每一个候选端点，写代码前先用公共守卫校验：

```python
from fetchers._shared.readonly_guard import assert_readonly_request, is_readonly_request

ok, reason = is_readonly_request(
    "https://<erp-host>/<path>",
    method="POST",  # 或 "GET"
    allowed_hosts=("<erp-domain>",),
)
```

- 凡命中 `PUT/PATCH/DELETE` 或 `WRITE_VERB_TOKENS`（如 `create`、`save`、`update`、`delete`、`audit`、`approve`、`cancel`、`settle`、`pay`、`refund`、`submit`）的端点**一律弃用**（哪怕只是路径名碰巧含 `pay`，如 `/report/pay-record/summary`，也绝不削弱守卫，改找不含写动词的纯报表端点！）；
- 新写抓取器的 `request_json()` 内部**每次发请求前**必须调用 `assert_readonly_request(...)`。

#### Step 4：跑 4 项“零 PII 守恒探针”再写映射（防止假成功、假截断、错账）
在正式生成 CSV 之前，用缓存令牌对新接口跑 4 项快速体检（只打汇总比值和条数，绝不打隐私行）：
1. **翻页与截断体检**：确认第 1 页和第 2 页内容确实不同（整页 SHA-256 指纹）；核对是否有 `total`，若请求 `size=200` 服务端只吐 `100` 须自动适配有效页长；
2. **口径与金额守恒体检**：
   - 对比明细/分日汇总之和 vs 系统官方总汇总，要求 `ratio == 1.000000`；
   - 核实成本是**移动平均基本单位成本**还是整箱进价/参考成本（严禁把整箱进价或参考成本混入基本单位销量！）；
   - 核实单据状态字段（作废单、未审核草稿、期初 `INIT` 行必须剔除或分列）；
3. **脏格式与三态体检**：
   - 检查金额/数量是不是带千分位逗号的字符串（如 `"9,000.00"`）或带中文单位（如 `"120袋"`），统一做正则数字清洗；
   - 检查无退货/无成本行返回的是 `None`、`""` 还是 `0`：只有接口 schema 明确逐行汇报退货且无退货时才写 `"0.00"`，真缺列必须留空 `""`（严守 `NULL ≠ 0`）；
4. **单模块权限降级体检**：扩展模块（应收/回款/采购/费用/盘点）各自独立 `try/except`，单模块 403/报错时经 `redact_secrets` 脱敏写入 `.module_warnings.json` 透传给 `summary.json["warnings"]` 并清理过期旧 CSV，绝不拖垮核心三表。

#### Step 5：按标准 8 表原子 `0600` 落盘，零行序依赖
- 照本文「第三部分」精确列名输出 CSV 到 `DEALER_DATA_DIR`，全部走原子临时文件 + `O_NOFOLLOW` + `0o600` + `os.replace`；
- 任何缺原生单号或按日汇总生成的 `doc_no` / `line_no`，**必须使用纯内容 SHA-1 哈希**（严禁用循环行号 `idx` 或自增 `seq`），确保重复拉取、滑窗重跑、分页顺序变动时 **100% 幂等、绝不重复算账**；
- 先拉近 7 天跑 `dealer_bundle.py` → `precheck_package(pkg)` → 真实本地 PostgreSQL `import_package()`，逐一检查驾驶舱 5 大 Tab 解锁状态，确认无误后再按 7 天切段补拉 30～90 天历史。

#### Step 6：给低等级模型的 8 条“绝对不要做”保命红线
1. **不要直接一上来就拉 90 天或 1 年**：大单量 ERP 必超时或触发服务端异常，**先拉 7 天跑通闭环，再按 7 天切段回补**！
2. **不要拿 Playwright 去硬拖滑块或写破解验证码脚本**：必触发风控；遇验证一律用原生桌面窗或请老板亲自完成。
3. **不要因为缺某个字段就补 `0` 应付过去**：缺成本补 0 会算出 100% 假毛利，缺退货补 0 会算出 0% 假退货率，缺库存补 0 会全店假缺货——**缺啥就留空标「待核」**！
4. **不要把整段 30 天汇总硬塞到同一天日期**：明天再跑一次 30 天滑窗就会换个截止日重复入账，金额直接翻倍——**汇总接口必须锁定精确营业日（查单头日期索引或稀疏二分+守恒校验）**！
5. **不要把 `idx`（第几行）当 `doc_no` 或 `line_no`**：翻页顺序一变就重算或串账，必须用原生业务单号或纯内容哈希。
6. **不要自己手写 SQL 往 `std_*` 表硬插数据**：绕过 `dealer_bundle.py` 和 `tabular_importer.py` 会破坏 `raw_documents` 留痕、1 分钱守恒、覆盖度账本和 RLS 约束——**一律只产出标准 8 张 CSV 交给底座入库**！
7. **不要在命令行 `--password`、`echo` 管道、日志或代码仓里留密码/Token/真实客户明细**：凭据只走 `--creds-stdin` / `--token-stdin` / `--manual` 且只落 `0600` 令牌缓存。
8. **不要把“脚本跑通（exit 0）”汇报成“数据对账无误”**：严格按五级状态诚实汇报，拉完后必须请老板/财务拿 ERP 原报表核对核心总额后再算正式可用。

---

## 五、本地双层闭环验收与合规检查命令

新适配或扩展任何 ERP 抓取器后，依次跑通以下 4 条验收门禁：

```sh
# 1) 静态检查 + 单元测试（含只读守卫、0600 权限、1 分钱守恒、precheck_package）
uv run ruff check src tests
uv run mypy src
uv run pytest tests/unit/test_auto_fetch_and_dealer_bundle.py -v

# 2) 真实 PostgreSQL 8 表端到端契约测试（验证全部 FK/CHECK/RLS 约束与 5 大 Tab 解锁）
uv run pytest tests/contract/test_v137_zhoupu_modules_pg_roundtrip.py -v

# 3) 若准备向官方开源仓回传新 ERP 适配或故障报告，先做公开面零泄密扫雷
uv run python scripts/build_public_tree.py /tmp/pub_check --allow-dirty
uv run python scripts/check_public_surface.py /tmp/pub_check --strict-clean
# 必须输出：公开面扫描：0 项需处理
```
