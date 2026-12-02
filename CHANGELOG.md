# 更新日志（Changelog）

本文件按 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 约定记录「经销商AI参谋」（原商贸Bot）公开版的重要变更。

## [1.0.0] - 2026-12-02（「经销商AI参谋」正式开源 1.0 首发：智谋罗盘新视觉 + 去公司名全功能可视化演示版 + 双读者 AI 自动部署/热更新/报障指南）

### 品牌升级与公开 1.0 里程碑
- **正式更名「经销商AI参谋」并启用全新「智谋罗盘」零外链矢量 Logo**：全面更新 PC 经营驾驶舱、手机版 `/m`、V2 业财核验 `/v2`、原单工作台 `/`、开箱初始化 `/setup`、多账号登录 `/login`、扫码确认 `/qr-login`、浏览器 Favicon、AGPL 页脚、群早晚报标题、MCP 服务与开源首页视觉（底层 `smb` CLI、`shangmao` 包名与 PG 迁移链 100% 向后兼容）；对外版本号正式启用 **`v1.0.0`**。
- **重做去公司名全功能可视化演示版（`smb seed-demo`）**：内置 100% 虚构通用快消 4 个月全链路演示数据集（36 家通用门店、24 个去品牌通用快消品、6 名虚构业务员 × 6 条线路、2 个仓库、覆盖销/库/店/采/配/盘点/应收/回款/费用/返利/银行回单，并内置 5 类典型异常），一键点亮 **10/10 驾驶舱视角**、**5/5 经营预警雷达引擎**、**V2 三因子毛利瀑布**与手机竖屏版，零真实企业名称与隐私。
- **新增「给经销商 + 给 AI」一体化双读者项目总说明**：根目录新增 [经销商AI参谋_项目说明与AI自动部署指南.md](经销商AI参谋_项目说明与AI自动部署指南.md)，支持经销商将单文档放入文件夹交给 AI 读取，自动完成仓库拉取、人机分离本机设密、ERP 导表接入、备份优先热更新以及程序报错自动脱敏回传开发者仓库闭环；同步清理公开接入手册中残留的旧示例地名。

## [2.1.12] - 2026-12-02（数据自适应「经营预警雷达」与一键闭环 + 规模化企业 5 大驾驶舱实盘硬伤彻底修复）

### 新增：数据自适应经营预警雷达（零拍脑袋阈值）
- **「🚨 经营预警」独立工作台 + 驾驶舱总览顶部高价值预警面板 + 群早晚报推送联动**：
  - 全程 100% 确定性 PostgreSQL SQL 核算（零 LLM 算账），由本企业真实交易利润分布与历史行为自动推导预警阈值，并在每条预警附带白话「算法推导依据」：
    1. **核心利润大户掉单预警**：自动划定帕累托前 80% 毛利/销售核心盘，计算每家店自身中位复购间隔，超出 `max(2 × 自身中位周期, 公司中位周期+7天, 10天)` 时触发，按预计月毛利/月销流失额降序排列并自动剔除内部业务员/测试账号；
    2. **动销测算真临期抢救预警**：结合真实到期日与近 30 天实际日均流速，仅对到期前自然卖不完的批次（`unsellable_qty > 0`）报警并按预计压货损失排序，畅销能卖完绝不误报；
    3. **价格倒挂 / 核心品毛利骤降预警**（仅成本可见岗位）：扫描本期真实成交价低于最小单位进价的亏损单及毛利率环比骤降 ≥ 5 pct 的主力品，直达亏损最大原单；
    4. **账面过期死货待核销提醒**：汇总已过保质期却仍在 ERP 账面未做报损核销的死货批次与挂账金额；
    5. **团队片区掉单异动预警**：对照团队自身中位业绩基线识别环比下滑 ≥ 30% 的业务员片区。
- **一键闭环处置持久化与白名单隔离**：新增 `GET /api/workbench/alerts` 与 `POST /api/workbench/alerts/action`，支持「派人跟进 / 已处理 / 忽略 30 天 / 非终端加白名单（永久免预警）/ 撤销恢复」，写入已有 `FORCE RLS` 表并记录审计日志；严守 `sales` / `ops` 零成本毛利泄露与跨租户隔离。

### 修复与体验重构（规模化实盘 5 大硬伤）
- **拉卡拉真效期还原与过期死货隔离**：自动识别拉卡拉导出中把 WMS 生产日期（`x14`）误标到 `expiry_date` 列的情形，按「生产日期 + 保质期天数（`expiration_days` / `expirationDays`）」还原真实到期日；多批次聚合时把已过期死货自动剥离至「待核销死货清单」并剔出可售库存，彻底消除「临期（剩余 -236 天）」假预警与少数过期瓶污染整品新鲜货的失真。
- **中文原单电子小票弹窗**：点击任意单号不再弹出程序员原始 JSON，改以老板秒懂的中文电子小票卡片 + 商品明细表（含线路、关联销退、退后净额、赠品徽章）呈现，原始技术字段折叠收口；同步升级手机端原单明细并严守 `sales` 列级授权（零进价泄露）。
- **铺货四象限与品类总览重构**：商品四象限 X 轴由两位小数离散占比改为连续「期间净销售额」，大 SKU 目录自动展示核心前 120 品（中位线按全量动销品计算），彻底根治 4,800+ SKU 压成 6 根竖条与 Y 轴 `2.3717999999999995` 浮点刻度缺陷，并新增「品类贡献与终端铺货总览」先看品类再钻单品。
- **沉默门店清单补齐区域/线路并按价值排序**：自动回落销售单 `route_name` 补齐缺失区域、自动剔除内部业务员/测试账号，并按历史采购贡献降序排列。
- **数据健康报表接入清单分主次展示**：将「ERP 业务报表接入状态」拆分为「已接入生效的核心报表」主表与默认折叠的「可选进阶扩展报表」，消除成片灰色未接入的误导感。

## [2.1.11] - 2026-12-02（35 万行实盘热修：修复 64KB UTF-8 跨界解码、局部缺进价库存估值误归零与 30 万行区域排行慢查询）

### 修复与性能优化
- **修复跨月回补时客户历史更名撞名触发唯一键崩溃**：`_upsert_customer_record` 在按 `external_code` 同步客户名变更前，检查目标店名是否已被同租户另一客户编码占用；若已占用则安全追加进 `aliases` 而不覆盖主名，杜绝跨月多批次导入 `UniqueViolation` 崩溃。
- **修复大 CSV 64KB 编码探测切中汉字误报**：拉卡拉流式 CSV 编码探测改用增量解码器（`final=is_eof`），消除超过 64KB 的 UTF-8/GB18030 中文文件在块尾恰好切在多字节字符中间时误报「无法解码」的问题。
- **修复「采购与库存健康」局部缺进价时总库存估值误隐藏**：`query_procurement` 直接按库内最新库存快照统计已覆成本品项数（修复此前读取 `stock_items` 不存在的 `on_hand` 键导致存在 1 个缺成本品项即整项估值降级为 `None` 的缺陷），全缺成本时继续严格保持 `None`（未接入）。
- **根治 30 万行级真实账套区域排行与门店生命周期慢查询**：
  - `_filtered_sales_base_sql` 直接带出 `o.route_name`，`overview`/`weekly`/`finance` 按 `(store_id, route_name)` 先聚合再关联物化后的 `store_latest_route`，消除 RLS 下对 30 万+明细行重复嵌套连接 `std_sales_orders` 触发的数十亿次比较；
  - `store_lifecycle` 将 `JOIN std_sales_order_lines` 改为半连接 `EXISTS`，消除 30MB 级外部磁盘排序，33 万行冷启动提速超 30 倍。

## [2.1.10] - 2026-12-02（拉卡拉适配器全面升级：原生识别离线快照 CSV 与原始 JSONL、内嵌退款 0 分误差拆分、多批次库存聚合与脏值清洗）

### 新增与升级
- **拉卡拉 `lakala-yunzhanggui` 原生支持三形态只读离线导出**：
  - 除原有云掌柜 B2B 分页 JSON（`*订单查询*.json`）与云收银导出外，新增原生识别标准化离线快照 CSV（`sales.csv` / `inventory.csv` / `stores.csv` / `promotions.csv`，流式低内存读取）与原始 JSONL 归档（`sales_orders_*.jsonl` / `inventory_*.jsonl` / `stores_*.jsonl` / `promotions_*.jsonl`），无需手写 `erp_mapping.yaml` 即可开箱即用。
- **内嵌退款守恒拆分与取消单严格隔离**：
  - 自动隔离 `order_status_code=8` 或含 `canceledTime` 的已取消订单（去隐私留痕，严禁混入已确认销售或重复扣减退款）；
  - 按 `退前折后销售额 = 净额 + 退款额` 守恒拆分行内退款（兼容 `qty_and_amount` 退货退款与 `amount_only` 仅退款），采用 0 分误差行价策略，同步写入 `returns`、`sales_lines` 与 `cost` 全域覆盖声明，彻底消除净销/退货率/毛利误报「待核」并直接解锁 V2 `L1 毛利瀑布`。
- **多批次库存聚合、最小单位成本对齐与脏日期清洗**：
  - 按 `(仓库, 商品, 快照日)` 聚合多批次库存（累加以总库存/可用量/占用量、按批次金额加权计算最小单位进价并同步规整大单位销售 `unit_conversion`/`unitChangeRatio` 至最小单位，消除多批次互相覆盖与大/小单位混算 12 倍估值偏差）；
  - 原生解析 8 位 `YYYYMMDD` 效期（兼容 `inventory.csv` 的 `expiry_date` 与 `inventory_*.jsonl` 的 `x14`），按仓品取最早有效效期解锁真实临期/过期预警，并自动将 `"0"` 与非法日期清洗为 `NULL`；
  - 将 4 位小数单品成本按 `ROUND_HALF_UP` 进位至分（0 成本付费行绝不伪造 0）；自动从门店档案与订单提取片区与专属业务员入湖 `std_assignments`（解锁团队人效），并全程严格剥离手机号、联系人、详细地址与个人备注等隐私列。

## [2.1.9] - 2026-12-02（从零盲测开箱体验打磨：服务端 302 跳登录、留痕表严格幂等、跨目录一键迁移与视角状态对齐）

### 修复与优化
- **受保护工作台入口真正服务端 HTTP 302 跳转登录**：完成首次建号后，未登录访问 `/cockpit`、`/v2`、`/m`、`/cockpit/m` 由服务端直接返回 `302 Found`（`Location: /login?next=...`、`Cache-Control: no-store, private`），同时保留前端会话过期兜底跳转，兼顾浏览器与健康探针/命令行体验。
- **原样复导全表（含 `raw_documents` 留痕表）严格零增行幂等**：重复导入同一批次时，除 26 张业务标准表继续保持零翻倍外，若该批次已留存对账回执，不再向 `raw_documents` 追加重复回执行，实现真正全库零增量幂等。
- **顶栏视角状态与逐页接口 `availability.status` 完全对齐**：统一 `bootstrap.tabs` 与 `/api/workbench/finance`、`procurement`、`fulfillment`、`expenses-roi` 的就绪/半就绪判定口径，消除顶栏报 `ready` 而单页接口报 `partial` 的口径偏差。
- **跨目录安全迁移与 CLI/JSON 顺手度提升**：
  - 新增 `smb db upgrade` / `smb db current` 与 `smb init --migrate`，`smb doctor` 亦自动定位包内/仓库 `alembic.ini` 与 `migrations/`，即使通过 `uv --project <路径>` 在仓库外运行也不再报 `No 'script_location' key`；
  - `smb users list` 支持省略 `--tenant`（单租户自动选中、多租户分组展示）；
  - `smb connectors run --dry-run --json` 在顶层直接透出 `contract_status`、`blocking_errors` 与 `warnings`（保留原 `contract_report` 完全向后兼容）；
  - 静默过滤 `openpyxl` 读取无默认样式 ERP 导出表时的良性 `UserWarning` 噪音。

## [2.1.8] - 2026-12-01（自定义积木手工拼装体验升级、新增库存盈亏与费用回单积木、未登录自动跳登录页）

### 修复与优化
- **自定义模块「积木手工拼装」交互与积木库升级**：
  - 点击「实时预览效果（零写库）」后自动平滑滚至下方真实数据预览区，增删/排序积木时保持当前滚动位置不再弹回顶部；
  - 积木选择下拉框优先展示已就绪积木并自动预选尚未添加的积木，消除一点击就重复添加第 1 块的困扰；
  - 新增 2 块可信数据积木：`fulfillment.inventory_moves`（库存盈亏与移动流水）与 `expenses.fee_and_bank_summary`（ERP 费用与银行入账回单总览），同步支持 AI 对话组页与严格岗位权限隔离；
  - 清理积木中的误报待核：`finance.margin_waterfall`、`finance.ar_top_balances` 在已核毛利一/应收齐全时直出就绪态（不再挂「部分口径待核」与空毛利二卡片），`fulfillment.gap_funnel` 缺商品级出库明细时干净展示锁定引导卡（不再出 4/5 待核指标），`team.order_taker_ranking` 更新为「业务员片区与业绩排行」。
- **未登录访问驾驶舱自动跳转登录页**：未登录或会话过期直接打开 `/cockpit`（或点击「刷新看板」「重置」）时，自动跳至 `/login?next=/cockpit`，消除「身份校验中…」卡死与冷冰冰的 `无法加载 overview` 报错。

## [2.1.7] - 2026-12-01（10 视角全点亮：舟谱库存盈亏、费用、回款与银行回单全打通 + 人效零待核精修）

### 新增与优化
- **舟谱履约盘点与费用回款四表打通（解锁全部 10 / 10 经营视角）**：
  - 自动识别《盈亏汇总表》商品级盘盈/盘亏小单位数量，精准提取统计区间截止日（严格跳过导出/打印时间行）并以虚拟全仓汇总口径入湖 `std_inventory_moves`（`move_kind='adjust'`），直接点亮「仓配与盘点」视角；
  - 自动识别《费用单汇总表》入湖 `std_fee_items`，直接点亮「费用与返利」视角及财务视角费用结构图；
  - 自动识别《账户收支明细表》，剔除期初余额与作废/取消单据后，将客户实收/预收款入湖 `std_payments`（同步点亮「毛利与应收」期间实收金额）、将银行账户入账入湖 `std_bank_receipts`；
  - 对《盘点盈亏单》（单头）、《配送单》（签收单头）与《调拨汇总表》（无双向仓明细）严格按 Fail-Closed 留存 `raw_documents` 原始凭据，绝不虚构商品级出库或调拨明细。
- **人效排行、仓配与费用页面零待核精修**：
  - 「人效排行」中当期 0 订单业务员的退货率与毛利率改以简洁 `—` 呈现（不再误显「待核」），未接入拜访跟进记录时自动隐藏全零「已核跟进」列；
  - 「仓配与盘点」增补商品名称关联与盘盈/盘亏计数统计，未接入商品级出库明细时自动收敛空表与待核卡片；
  - 「费用与返利」直出期间银行账户入账回单统计，未接入厂家返利台账与结算单时自动收敛「待开通」空块。

## [2.1.6] - 2026-12-01（客户档案 Excel 数值序号规范化热修）

### 修复
- **舟谱《客户档案》纯数字序号防浮点污染**：Excel 导出将纯数字「客户唯一序号」序列化为 `1884.0` 形式时，自动规范化为纯文本整数序号（`1884`），确保通过连接器防数值污染契约门禁并零报错入湖。

## [2.1.5] - 2026-12-01（V2 毛利瀑布全解锁、客户档案专属员工管辖与三档库存换算升级）

### 新增与优化
- **V2「L1 毛利瀑布」真实数据全解锁**：
  - 舟谱适配器自动识别《品牌销售明细》中空白业务属性的退货结算/换货退回单（`TD*`/`THJS*`）及带数量负金额调差行（`调差`/`折让`/`返利`/`补差`/`扣款`/`价差`），原生拆入 `std_returns`/`std_return_lines`（保持净销售到分核平并彻底消除负单价行误拦截）；
  - 补齐赠品行官方记账成本挂接及 `sales_lines`/`cost` 双域同步覆盖上报，纯金额无实物行（`base_qty=0`）与官表显式核实 0 价 0 成本行不再误锁瀑布；
  - V2 工作台初始化自动按账套最近两个有数月份填充「基期/当期」，月初打开即可直接展示三因子毛利瀑布。
- **客户档案「专属员工」片区管辖标准入湖**：
  - `StandardPackage` 与 `tabular_importer` 原生支持 `assignments` 表幂等入湖 `std_assignments`；
  - 舟谱适配器自动识别《客户档案》并严格跳过老板姓名、电话、地址等个人隐私列，仅提取门店与专属员工归属，直接升级驾驶舱「人效排行」至完整片区管辖考核并支持业务员行级隔离（RLS）。
- **三档单位换算解析升级**：支持解析 `1件=20袋=5kg` 等三档等式换算，显著提升多档混合单位库存的自动折算覆盖率与库存估值完整度。

## [2.1.4] - 2026-12-01（应收快照日回退与库存效期列零待核精修）

### 修复与优化
- **最新应收快照智能回退**：当应收快照日（如月初导出日）晚于销售截止日（`as_of_date`）导致 `<= as_of_date` 无快照时，总览与财务视角自动回退读取最新可用应收快照并同步展示客户欠款排行，避免误显示 `¥0.00`。
- **库存效期明细零待核高亮**：当部分仓品已接入临期预警时，无临期记录的常规库存行在前端展示简洁 `—`，临期与过期行以红/橙徽标突出显示（后端契约保持不变）。

## [2.1.3] - 2026-12-01（舟谱官方成本/毛利、临期预警、应收账款与采购明细全链路点亮）

### 新增与优化
- **舟谱逐行记账成本与毛利一自动补全**：自动识别同目录官表《销售结算明细表》，按精确`（结算单号 + 商品 + 结算金额）`将官方记账成本挂接到销售明细行，直接点亮总览/周度/商品/人效/财务的「毛利一」「毛利率」以及 V2「L1 毛利瀑布」拆解。
- **库存实物成本与商品档案进价自动入库**：优先读取《库存查询》中的`实物成本金额`计算加权移动单位成本（精准对齐账面库存估值），并以《商品档案》中的`进价(大单位)`按换算关系折算兜底；同步升级 `tabular_importer` 跨批次冲突回填，后导批次可安全补齐先建商品的 `unit_cost_cents` 与库存 `expiry_date` 且不破坏幂等性。
- **临期预警、应收汇总与采购订货全量适配**：
  - 自动读取《临期库存明细 / 临期预警明细》，将最早到期日期精准合并至对应仓品库存快照（绝不重复累加库存量），点亮库存临期预警与 V2 临期风险台账；
  - 自动读取《应收款汇总表》入湖 `std_ar_snapshots`，点亮财务视角客户应收余额与排行；
  - 自动读取《采购订货明细表》（兼容带单位数量如 `50袋` 并按金额到分校验）入湖 `std_purchase_orders` / `std_purchase_order_lines`，点亮采购订单、供应商与进价追踪；
  - 严格 Fail-Closed 识别无 SKU 行的《出库单》单头至原始凭据，避免空行履约视角刷屏待核。

## [2.1.2] - 2026-12-01（舟谱内置退货原生拆分、三态纠偏与驾驶舱极简去噪）

### 修复与优化
- **舟谱《品牌销售明细》内置退货行原生拆分**：自动识别《品牌销售明细》中 `业务属性` 含「退货」的负结算行并拆入 `std_returns` / `std_return_lines`（正退货额），精确满足 `退前毛销售 − 销退 = 净销售` 到分核平；同步点亮全部对应业务日 `returns` 覆盖，彻底解锁总览净销与桑基图、周度趋势、门店排行与商品 ABC 帕累托图（无内置退货行的销售表仍保持严格 Fail-Closed）。
- **三态严守纠偏（NULL ≠ 0）**：
  - 缺进价成本时，采购库存视角 `inventory_value_cents` 严格返回 `None`（前端展示「未接入」，绝不伪报 `¥0.00`），且重点商品库存柱状图自动改用可售数量绘制；
  - V2 毛利瀑布在锁定且无已核成本销售额时，`to_internal_payload()` 金额字段返回 `None` 不再输出 `0` 占位。
- **MCP 辅助局域网链接端口修正**：`get_cockpit_links` 自动继承 `SMB_WEB_BASE_URL` 实际监听端口（不再写死 `8000`），并过滤代理虚拟网段（`198.18.0.0/15`）与链路本地地址。
- **驾驶舱界面极简瘦身**：
  - 缺失售后日期超过 3 天自动折叠为区间摘要（如 `2026-09-20~2026-11-28（共 66 天）`），精简顶部一句话经营结论；
  - 周度、商品、人效、毛利与库存明细表自动隐藏 100% 未接入的空列（如未接进价时的毛利列、未接效期时的效期判断列），改在表头轻标提示，消除满屏重复「待核」与冗长口径说明文案。

## [2.1.1] - 2026-12-01（公开仓从零真实试装热修复）

### 修复
- **舟谱官方多单位销售明细适配修复**：
  - 当单份舟谱《品牌销售明细》尾行结算金额与全部明细逐行求和精确核平（容差 `0.00`）、且结算数量列因多单位折算/退货正数混排导致数量合计与尾行差异显著超出全部 0 元行数量和时，放行官表行序键并显式披露口径说明；同时继续严防单单位表复制 0 元赠品行。
  - 在尾行金额精确核平的前提下，兼容官表自带单价但缺结算数量的已结算行按纯金额行（`base_qty=0`、保留精确结算金额）保真入账并输出披露告警；无尾行核平的异常缺数量常规销售行仍硬阻断。
  - 歧义待核行的客户明细原行仅留存本地数据库 `raw_documents`，不再写入 `source_diagnostics` / `--report-out` 诊断 JSON，消除导出诊断文件泄露原始客户明细风险。
- **核心版本更新命令循环导入修复**：将 `shangmao.api.__init__` 改为延迟导出 `create_app`，彻底修复冷进程运行 `smb update check` 触发 `modules.spec` 循环导入 `ImportError` 崩溃。
- **`smb doctor` 真实自装体验修复**：未导入演示种子（`smb seed-demo`）的全新迁移空库不再误报 `FAIL`（改为 `INFO` 引导），已导入真实企业账套的实例自动识别为 `PASS  业务数据（已接入真实账套）`，避免真实环境执行 `smb doctor` 或 `smb update apply` 误失败。
- **移动端根路径自动分流**：手机浏览器直接访问 `/`（未指定 `?page=`/`?doc_no=`/`?classic=1` 等参数）时自动 `302` 跳转至 `/m`（`/?demo=1` 跳转 `/m?demo=1`），与说明文档保持一致。

## [2.1.0] - 2026-12-01（V2.1 开源自装完整首发版 · Wave 1 ~ Wave 4A 收口）

### 新增
- **Wave 4A · WorkBuddy 只读 MCP 直连、企微/飞书/钉钉群早晚报与全量终审（`V21-WO-10` ~ `12`）**：
  - 新增迁移 `0021`：建立 `sys_api_tokens`（全表 `FORCE RLS`，库内仅存 SHA-256 哈希与 `readonly` 作用域）及受限 `SECURITY DEFINER` 函数 `fn_auth_lookup_api_token` / 签发 / 审计列表 / 单条与员工级批量吊销函数；员工停用或改岗时自动秒级作废其名下全部只读密钥。
  - 新增 `src/shangmao/mcp_server/` 与 `smb mcp-serve`（支持本机零网络 `stdio` 与局域网/隧道 `streamable-http` + Bearer Token 实时核验 + DNS Rebinding 防护）：暴露 9 个确定性只读经营工具（`get_company_overview`、`get_weekly_trend`、`get_gross_margin_waterfall`、`get_top_products_and_customers`、`get_inventory_and_expiry_alerts`、`get_safety_floor_and_dirty_check`、`get_today_actions`、`list_and_query_custom_boards`、`get_cockpit_links`），与 `/api/workbench/*` 数值 100% 一致，内置 `NULL ≠ 0` 披露与业务员硬拦截；在 `/cockpit` 内置「🤖 AI工作台」个人自助发钥/3 行配置复制与管理员全员审计吊销抽屉，配套《WorkBuddy 只读 MCP 直连指南》（[docs/workbuddy-mcp-guide.md](docs/workbuddy-mcp-guide.md)）。
  - 新增迁移 `0022`：建立 `im_webhook_subscriptions` 与 `im_webhook_delivery_logs`（全表 `FORCE RLS`，仅 `boss`/`admin` 可管理）。
  - 新增企微/飞书/钉钉群机器人早晚报推送引擎（`src/shangmao/im/webhooks.py`、`src/shangmao/api/webhook_routes.py`、`scheduler/jobs.py`）：仅放行三平台官方 HTTPS 域名 + DNS 公网防 SSRF + 禁止重定向；支持飞书/钉钉 HMAC-SHA256 加签与失败退避重试留痕；`sales_team` 业务群推送前经 `contains_sensitive_keys` 与敏感词双层二次扫雷，确保 0 成本毛利泄露；管理员后台新增「📢 群早晚报」配置页与一键「发送一条测试日报」。
  - 完成 `V21-WO-12` 独立对抗安全复审、全链路零到一演练测试与干净无历史 V2.1 开源候选包生成验证。
- **Wave 3 · 看板热更新底座、核心版本升级与统一工作台导航（`V21-WO-07` ~ `09`）**：
  - 新增迁移 `0020`：建立 `hotfix_update_sources`、`hotfix_installed_packs`、`hotfix_pack_revisions`（仅追加修订历史，全表 `FORCE RLS`），并为 `cockpit_custom_modules` 增加包来源字段（同步授予 `smb_sales` 只读列权限）。
  - 新增 `shangmao.updater` 热更新引擎：Ed25519 签名校验（显式声明 `cryptography>=43.0`，内置官方公钥 + `SMB_EXTRA_TRUSTED_PUBKEY` 扩展）、防 Zip Slip / 大小上限 / 逐文件 SHA-256 与 6 道 `compile_module_spec()` 安全门禁校验、单事务免重启热发布至 `cockpit_custom_modules`、按修订历史一键原子回滚与下架；提供首批 2 个示例官方看板包（临期滞销专项监控包、高价值客户流失预警包）。
  - 新增核心版本检测器与安全升级工具（`smb update check` / `smb update apply`）：验签官方 `releases-manifest.json`、校验 wheel SHA-256、升级前强制调用 `pg_dump` 自动备份当前库（权限 `0600`）、执行受控包安装与 `alembic upgrade head` 及 `smb doctor` 自检，异常时给出明确回滚恢复命令。
  - 在 `/cockpit` 内置「📦 看板市场与热更新」管理中心（仅 `boss`/`admin` 可操作，支持红点提醒、配置官方/国内加速镜像源、在线热安装与升级、离线 `.smbpack.zip` 上传安装、一键回滚与卸载）。
  - 打通 `/`、`/cockpit`、`/v2`、`/m` 四套工作台的统一顶栏导航（`unified_nav.css` + `unified_nav.js`，零外链、零内联脚本、零 XSS）：一键切换经营全貌驾驶舱 / 今日要办与核验 / 原单与本体 / 权限管理 / 看板热更新，展示登录人姓名与岗位徽章、手机扫码、修改密码与退出登录；手机端点击顶部角色胶囊弹出账号与工作台切换抽屉；登录与首次初始化按 UA 自动分流（手机端直达 `/m`、电脑端直达 `/cockpit`），首页 `/` 提供一键直达经营全貌入口。
- **Wave 2 · 单机多账号与分权后台（`V21-WO-04` ~ `05`）**：
  - 新增迁移 `0019`：建立 `sys_users`、`sys_sessions`、`sys_qr_login_tokens`、`sys_auth_audit_logs` 四张全表 `FORCE RLS` 认证表及受限 `SECURITY DEFINER` 认证函数。
  - 新增 `shangmao.auth` 认证包：`hashlib.scrypt` 加盐强哈希与复杂度策略、256-bit 随机令牌（库内仅存 SHA-256）`HttpOnly + SameSite=Lax + HTTPS Secure` 会话 Cookie 与受控只读 API Bearer Token、IP+账号双维度防爆破限流（429 锁定）与可信反代真实 IP 解析、Host 白名单防 DNS Rebinding 中间件。
  - 统一 `cockpit_auth.py` 与 `app.py` 认证链；新增 `smb users`（`create`/`list`/`reset-password`/`disable`/`enable`/`revoke-sessions`/`create-token`）命令行运维兜底命令。
  - 新增零外链 `/setup` 首次初始化页（咨询锁防并发抢注）、`/login` 登录页（防开放重定向）及集成进 `/cockpit` 的「权限与员工账号管理」面板（支持 5+1 岗位管理、绑定 ERP 业务员、离职停用秒踢下线、重置密码、只读令牌签发与近期安全审计日志）。
- **Wave 2 · 受保护局域网模式与手机扫码访问（`V21-WO-06`）**：
  - `smb serve --lan` 自动触发口令/密钥/混库三道安全闸门、开启 Host 白名单防 DNS Rebinding 并打印本机局域网访问与手机版入口地址。
  - 新增零外部依赖的 ISO/IEC 18004 离线 SVG 二维码生成器（`qr_svg.py`）、PC 驾驶舱右上角「📱 手机扫码」弹窗（局域网扫码 + 外网 HTTPS 扫码 + 60 秒一次性免输密扫码授权码与一键撤销）、管理员后台「外网与扫码设置」及防 SSRF HTTPS 连通性自检，配套《3 分钟免费外网穿透指南》（[docs/remote-access-guide.md](docs/remote-access-guide.md)）。
- **Wave 1 · 开源合规、安全加固与数据库纵深（`V21-WO-01` ~ `03`）**：
- 补齐开源合规文件：`CODE_OF_CONDUCT.md`、`NOTICE`、`CHANGELOG.md`、`docs/RELEASE_NOTES_v2.1.md`。
- 四套前端入口（`/`、`/cockpit`、`/m` & `/cockpit/m`、`/v2`）页脚统一展示 AGPL-3.0-only 开源许可与源码获取链接，支持 `SMB_SOURCE_URL` 环境变量覆盖（遵循 AGPL v3 第 13 条）。
- 新增全局安全响应头与请求体上限 ASGI 中间件（严格 `script-src 'self'` CSP、HSTS、413 限流），生产默认关闭 `/openapi.json`。
- 新增启动期安全闸门：生产与局域网模式拒绝默认/弱数据库口令与弱签名密钥；演示模式默认强制本机回环并严禁与真实企业账套混库；`smb doctor` 同步增加口令强度自检。
- 新增迁移 `0018`：`im_user_bindings` 增加 `corp_id` 与渠道唯一约束、撤销 `USING(true)` 全表读策略并改用受限 `SECURITY DEFINER` 函数 `fn_resolve_im_binding`；为 9 张高频表补齐 13 个 `tenant_id` 复合索引；收紧 `smb_app` 为 `NOINHERIT` 并新增全表 `FORCE RLS` 自动守门契约测试。
- `alembic.ini` 显式配置 `path_separator = os`，消除 Alembic 路径分隔符弃用告警；`.github/workflows/ci.yml` 增加 Python `3.11` 与 `3.13` 双版本矩阵验证。

### 变更
- 统一 `pyproject.toml`、`src/shangmao/__init__.py`、`uv.lock` 版本号为 `2.1.0`。
- 离线 Apache ECharts 从 `5.5.0` 升级至 `6.1.0`（修复历史 XSS 风险），同步更新 `THIRD_PARTY_NOTICES.txt` 与图表动态文本/颜色转义，并将 `/v2` 内联脚本外置至 `/static/v2/v2_app.js`。
- AI 对话定制（`composer.py`）出网前强制核查租户 V2 零外传锁（`pure_on_premise_template_only`）与全局 `SMB_ZERO_EGRESS` 开关，Fail-Closed 拒绝外发。
- `signed_link.py` 移除旧版无 nonce 签名兼容并强制 `SMB_LINK_SECRET` ≥ 32 字节；`/d` 拦截浏览器预取与 IM 预览爬虫避免误消费，同时支持 `POST /d`。
- 统一 `safety_floor.py`、`master_dirty_checks.py`、`semantic/registry.py`、`api/app.py` 金额舍入为 `Decimal` + `ROUND_HALF_UP`。
- 升级 `scripts/check_public_surface.py` 与 `docker-compose.yml` / `deploy/pg-init/10_roles.sql`，更新 `SECURITY.md`、`CONTRIBUTING.md` 与公开版 `README.md`。

### 修复
- 修复 `POST /api/workbench/ontology/preview-rule` 缺 Demo/CSRF 校验、`target_doc_type` 触发 `KeyError 500` 与恶意正则 ReDoS 风险。
- 修复 `0005` 迁移降级残留，验证 `alembic downgrade base && alembic upgrade head` 完整无报错往返。
- 清理历史迁移注释、测试夹具与架构图元数据中的非通用标识，保证公开面扫描 `0 项需处理`。
- 修复公开树 CI 执行 `test_build_public_tree_utf8_zip_chinese_paths` 时因内部发版脚本不存在而失败的问题。

---

## [2.0.0-closeout] - 2026-12-01

- 合龙经营驾驶舱十视角重构、积木与 AI 隐私脱敏自定义模块、移动端驾驶舱（`/m` 与 `/cockpit/m`）、V2.0 行动闭环与业财核验工作台（`/v2`）、历史只读 What-If 沙盘、影子运行五门禁及大账套性能治理（迁移 `0017`）。详见 [V2.0 发布说明](docs/RELEASE_NOTES_v2.0.md)。

## [0.2.0] - 2026-11-27

- 首批公开版底座发布：PostgreSQL 16 + FORCE RLS 多岗位隔离、标准包导入与两道对账、商贸本体基座、三厂商离线只读连接器与本机自助只读 MCP 参考样板。详见 [v0.2.0 发布说明](docs/RELEASE_NOTES_v0.2.0.md)。
