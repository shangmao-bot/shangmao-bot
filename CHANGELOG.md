# 更新日志（Changelog）

> **版本编号说明（2026-12-30）**：现行版本语义为 **1.x**（最新 `v1.7.21`，2026-12-30）。
> 仓库内同时存在 `v2.1.x` 系列 Tag（2026-12-01～12-02），那是**旧编号体系遗留**，不是"比 1.5.1 更新"。
> 按版本排序请用日期：`git for-each-ref --sort=-creatordate refs/tags`。

本文件按 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 约定记录「啄客AI」（原经销商AI参谋 / 商贸Bot）公开版的重要变更。

## [1.7.21] - 2026-12-30

> 注：`v1.7.20` 候选未正式对外发布，其全部变更（迁移 `0045` 跨年多客精度与五态成本治理、迁移 `0046` 百万行大账套 `FORCE RLS` 双日汇总秒级看板与并发防脏读、智能问数与对账边界闭环）均已合并纳入本版随 `v1.7.21` 一并交付。

- **全仓前端纯 DOM 加固与零 `innerHTML` 棘轮**　将 `v2_app.js`、`charts.js`、`admin_users.js`、`mobile_qr.js` 4 个历史前端模块的 41 处 `.innerHTML` 彻底重构为纯 DOM API（含 SVG 命名空间与收据抽屉 `DOMParser` 白名单清洗），同步新增全仓 `.innerHTML` 棘轮门禁锁定 29/30 非三方前端文件永保 0 处 `.innerHTML`。
- **11 套 ERP 只读抓取套件全量类型化、规范文档与边界缺陷修复**　全部 28 个抓取脚本通过严格类型检查与 `ruff` 零容忍门禁（`check_fetchers_gate.py`）；补齐全部 9 家缺失的 ERP `API_SPEC.md` 达到 11/11 全覆盖；同步修复拉卡拉日志计数变量错用、用友 T+ 直登非对象响应静默吞错、`record_path`/`url` 空值强转、舟谱依赖导入探测与配置损坏非对象 JSON 防护等边界问题。
- **架构解耦、静态门禁升级与回归覆盖扩容**　将 55 个零依赖 Pydantic DTO 从 `api/cockpit_schemas.py` 下沉至 `schemas/cockpit.py`（保留 100% 兼容重导出，架构反向依赖白名单从 25 条压减至 12 条）；启用 `mypy warn_return_any = true` 与全测试集 `ruff PT` 规则（覆盖 `tests/`、`extract_readonly/tests/` 与离线测试）；新增 336 项离线单测与回归断言，不改动任何财务核算公式、SQL 或数据库权限口径。
- **升级**　从现役公开版 `v1.7.19` 升级至 `v1.7.21` **包含 2 个新增数据库迁移**（随 `v1.7.20` 合并纳入：`0045_wo71_qty_precision_and_cost_state`、`0046_wo72_wave3_return_cost_and_daily_rollup`，共 49 个单头迁移；从 `v1.7.20` 升级则零新增迁移）。请先停服并验证备份可恢复，沿用原数据库和实例目录，执行 `uv run smb db upgrade` 确认迁移头为 `0046_wo72_wave3_return_cost_and_daily_rollup`；容器或跨机部署须持久化挂载 `<SHANGMAO_HOME>`（或固定注入 `SMB_PII_REDACTION_SECRET`）并与数据库分开备份；重启后强制刷新浏览器（Ctrl+F5 / Cmd+Shift+R）。

## [1.7.20] - 2026-12-29（未正式发布，已并入 1.7.21）

- **跨年多客精度与成本治理（迁移 `0045`）**　订单/退货/库存数量列扩展至 `NUMERIC(18,6)` 根治多位小数退货整包拒收；销售行引入五态 `cost_state`（`known_positive`/`known_sub_cent`/`confirmed_zero`/`missing`/`suspicious_placeholder`）严守成本列级隔离，隔离疑似占位成本同时保留合法低价品并拒收矛盾输入；库存快照支持 `partial_lots_sum` 保留已知批次货值且绝不稀释单价，负库存保留有符号负货值；含手机号/证件号样式的业务键改用库外 256-bit 随机密钥（`<SHANGMAO_HOME>/pii_redaction_secret.key`，权限 `0600`）原子落盘做不可逆 HMAC 替换。
- **百万行大账套架构提速与并发防脏读（迁移 `0046`）**　退货成本直落 `std_return_lines.erp_cost_amount_cents`（严禁授予 `smb_sales`）彻底消除查询路径扫描 `raw_documents`；新增 `FORCE RLS` 普通日汇总表 `rpt_daily_store_sales`（业务员仅授非成本列 + 片区行隔离）与 `rpt_daily_product_sales`（仅限内部员工 `smb_staff`、对 `smb_sales` 零授权），配套按事务 `xid` 追加的脏标记表 `rpt_rollup_dirty_marks`、4 类语句级触发器（覆盖 `INSERT`/`UPDATE`/`DELETE`/`TRUNCATE`）、租户级咨询锁与 `SAVEPOINT` 刷新保护；同步优化门店生命周期、售后覆盖、纯 SQL 复购预警与一店三卡提炼，255 万行 365 天核心看板稳态响应全部压进 5 秒内并与实时 SQL 保持分厘一致。
- **智能问数与对账边界闭环**　修复问数证据指标/日段/双店核验、单仓拦截、环比可比与纯退货保留边界，统一关联退货成本先乘后除再 `ROUND(..., 6)` 消除 1 分舍入差。
- **升级**　从 v1.7.19 升级至 v1.7.20 **包含 2 个新增数据库迁移**（`0045_wo71_qty_precision_and_cost_state`、`0046_wo72_wave3_return_cost_and_daily_rollup`，共 49 个单头迁移）。请先停服并验证备份可恢复，沿用原数据库和实例目录，执行 `uv run smb db upgrade` 确认迁移头为 `0046_wo72_wave3_return_cost_and_daily_rollup`；容器或跨机部署须持久化挂载 `<SHANGMAO_HOME>`（或固定注入 `SMB_PII_REDACTION_SECRET`）并与数据库分开备份。

## [1.7.19] - 2026-12-28

> 注：`v1.7.17` 与 `v1.7.18` 候选未正式对外发布，其全部变更（自带模型参谋陈述—证据架构升级与知识撤回治理、整单含赠毛利预警、双汇云商只读核对、跨月销退查询优化）均已合并纳入本版随 `v1.7.19` 一并交付。

- **参谋问答请求总时限覆盖鉴权阶段**　同步 `/api/workbench/advisor/chat` 与流式 `/api/workbench/advisor/chat/stream` 在路由入口即启动总时限计时，将会话鉴权耗时纳入整轮绝对预算，避免高负载下超时叠加。
- **升级**　从 v1.7.16（或未发布的 v1.7.17 / v1.7.18 候选）升级至 v1.7.19 均无新增数据库迁移。停服并验证备份可恢复后，沿用原数据库和实例目录，执行 `uv run smb db upgrade`，确认迁移头为 `0044_snapshot_editions`，重启并刷新看板。

## [1.7.18] - 2026-12-28（未正式发布，已并入 1.7.19）

> 注：`v1.7.17` 候选未正式对外发布，其全部变更（整单含赠毛利预警、双汇云商只读核对、跨月销退查询优化）已合并纳入本版随 `v1.7.18` 一并交付。

- **自带模型参谋陈述—证据架构升级**　按行、主体与账期在本机组装确定性证据包（`L*` 账本实数 / `R*` 经营红线 / `K*` 知识参考 / `X*` 情景假设），模型回复中的数字与本机账本原值逐项绑定；未核实数字改为原位 `〔待核〕` 标注，不再因单个表达偏差整篇拦截。新增本机派生算子，占比与差额统一由本机按 `Decimal` 精确核算并严守 `NULL ≠ 0`。
- **问答提速与确定性预取**　默认取消每轮问答前置规划往返（保留 `SMB_HARNESS_USE_QUERY_PLAN=1` 兼容回退开关），精简系统指令，本机查账后自动按当前风险与缺口确定性预取授权知识卡与完整度提示，显著缩短首字与整轮响应时间。
- **知识卡四支柱治理与红线标注**　支持知识卡状态、内容摘要指纹缓存与按账套隔离的本地撤回屏蔽（仅老板/管理员经 `/api/workbench/knowledge/revocations` 管理，文件损坏按安全默认拒绝）；普通企业规则冲突以红线提示卡呈现并剥离冲突可执行动作，资金安全带与岗位权限继续维持硬阻断。
- **驾驶舱参谋界面升级**　纯 DOM 渲染证据来源卡、内联数字出处标注、红线提醒卡与提示条，严格保持零 `innerHTML` 与 CSP `script-src 'self'`。
- **升级**　从 v1.7.16（或未发布的 v1.7.17 候选）升级至 v1.7.18 均无新增数据库迁移。停服并验证备份可恢复后，沿用原数据库和实例目录，执行 `uv run smb db upgrade`，确认迁移头为 `0044_snapshot_editions`，重启并刷新看板。

## [1.7.17] - 2026-12-28（未正式发布，已并入 1.7.18）

- **整单含赠毛利预警**　「经营预警 → 价格倒挂与毛利骤降」新增一项明细。有价商品逐行都不亏，加上明确标记的赠品成本后整单毛利为负时，可查看客户、金额和原单。仅有成本查看权限的岗位可见，不重复计入倒挂损失。退货另计，未抵厂家补贴，未扣配送等费用。
- **双汇云商只读核对**　使用项目 ZIP 或 Git 源码中的[独立采集工具](docs/双汇云商只读月结.md)，在用户授权且已登录的账套中按月读取报表。`smb fetch import-bundle shys` 仅支持 `--dry-run` 离线预检及内存试算。未接入一键登录、定时抓取或正式入库。
- **跨月销退查询**　按同一账套的原单行回查退货成本，减少长账期查询的重复扫描。成本取值和毛利计算口径不变。
- **升级**　从 v1.7.16 升级无新增数据库迁移。停服并验证备份可恢复后，沿用原数据库和实例目录，执行 `uv run smb db upgrade`，确认迁移头为 `0044_snapshot_editions`，重启并刷新看板。

## [1.7.16] - 2026-12-28

- **整批订单分析**　企业可自备 DeepSeek 官方密钥，在「数据健康」中选取已导入批次和 Flash 或 Pro。预览在本机完成，确认本批范围和费用后才会发送匿名摘要。结果供复核，不改账、不回写 ERP。默认抓取、导入和核算无需模型。
- **接入与计费**　新配置的 DeepSeek 问答模型默认使用 `deepseek-flash`。保留已有配置。「测试连接」会发起模型请求，可能计费。详见[配置与操作](docs/erp-fetch-playbook.md#抓取后的整批订单分析)。
- **商品识别**　支持可选的本机只读 GTIN 标品词典，发布包不含实际商品库。
- **许可变更**　请在使用前查看 [MITNC-1.0 许可](LICENSE)及 [NOTICE](NOTICE) 中关于 Anthropic 访问和模型训练的限制。
- **升级**　从 v1.7.15 升级无新增数据库迁移。停服并验证备份后沿用原实例和数据库，执行 `uv run smb db upgrade`，确认数据库位于 `0044_snapshot_editions`，重启服务并刷新驾驶舱。

## [1.7.15] - 2026-12-22

本版完成**全链路经营可信度深度加固**（涵盖数据归属隔离、库存快照有效版本与多来源隔离、红冲净销与 B 级单据计数同步核验、ROI 活动期真实零与未到期边界、拜访卡同店同日多商品防覆盖、返利/整月覆盖与盈亏分组取整守恒）、**端侧轻量三层增长诊断引擎全链路接通与会员安全加固**，并新增**一键生成带啄客 Logo 的桌面本地看板快捷方式**与**离线演示看板全维升级**。本版**包含 3 项新增数据库迁移**（`0043_action_net_sales`、`0043b_action_document_counts`、`0044_snapshot_editions`，共 47 个迁移，唯一单头 `0044_snapshot_editions`），旧版升级请务必执行 `uv run smb db upgrade`。

### 本版变化

- **全链路经营可信度深度加固（迁移 `0043` / `0043b` / `0044`）**：
  - **数据归属与按码回放隔离**：贯通来源客户编码、送达门店与业务员归属链路，隔离跨店/多源歧义并按来源编码精确回放，杜绝同名门店或跨源数据串账。
  - **库存快照有效版本与老库恢复隔离（迁移 `0044_snapshot_editions`）**：引入 `snapshot_editions` 有效版本、退场日期与 `legacy_scope`（全表 `FORCE RLS`），区分全量与增量快照并保留逾期效期锁；老库升级兼容更晚显式全量快照退场，同时严格维持多来源（如舟谱与拉卡拉）账套隔离与历史回看完整性。
  - **行动结案与红冲净销同步核验（迁移 `0043_action_net_sales`、`0043b_action_document_counts`）**：B 级行动复核按业务日有符号明细同步红冲净销、部分冲销与单据计数守卫，跨窗单头冲销显式标为待核，并对齐剩余倒挂量计算。
  - **ROI、拜访卡、返利与盈亏边界收口**：活动期经逐日覆盖证实的真实零销售正常核算并显式披露，未覆盖缺口与未到期复盘分别锁定 `not_computable_empty_window` / `not_computable_review_not_due`，基期零销售锁定 `not_computable_missing_baseline`；手机端拜访卡去重键纳入 `product_id` 防止同店同日多商品覆盖真实同品反证；统一投产证据、整月与独立对账证据、返利区间、分级达标与盈亏分组取整守恒；核实学习观察窗与签认版本，严格分列预测改善与实际改善。
- **端侧轻量三层增长诊断侧车接入与会员安全加固**：
  - **会员安全加固**：隔离 Ed25519 信任根，强化本地防时钟回拨高水位（HWM）守卫与远端专家 MCP 安全校验。
  - **零 Pickle 纯 JSON 端侧三层诊断侧车全链路接通**：在预警雷达、早报巡检、MCP、V2 API 与 CLI 中接通轻量端侧诊断推理（进程内线程安全热缓存，严格服从硬账务安全阻断）；模型权重仅从本机实例目录 `~/.shangmao/models/` 加载，公开仓库零权重，缺包或异常时 100% 静默回退确定性规则。
- **一键桌面联网看板 Logo 快捷方式与离线演示看板升级**：
  - **跨平台桌面快捷方式（`smb open-cockpit` / `smb create-shortcut`）**：单机启动打开看板时自动在 Windows / macOS / Linux 桌面生成带啄客 Logo 的本地联网看板网页快捷方式，方便老板日常一键直达。
  - **离线演示看板增强**：补齐离线演示 HTML 的商圈与卖进、一店三卡、岗位隔离与目标下钻体验，并同步更新部署引导文档。

### 升级提醒

- 本版包含 3 项新增数据库迁移（`0043_action_net_sales`、`0043b_action_document_counts`、`0044_snapshot_editions`），从 v1.7.14 或更早版本升级请先停止旧服务并备份验证，再执行 `uv run smb db upgrade`。
- 舟谱旧账缺少原交易成本时毛利仍显示待核，请按[舟谱历史账升级](START_HERE.md#舟谱历史账升级)在独立空库核对补证包。

## [1.7.14] - 2026-12-20

本版全面升级 **Pure Harness 纯净多轮查账参谋（扩展至 22 个本机确定性只读查账工具 + 3 个新经销专家订阅会员 MCP 工具）**，落地**字段级四域证据链核验引擎（`advisor_evidence.py`）与回答溯源面板**、**专家入参服务端实证绑定与会员订阅安全验签加固**、**自费活动增量 ROI 严格三态核算与终端门店退货排行物理去二批**，并补齐 **SSE 流式请求统一截止时间、断连即时取消与请求幂等防护**。本版**无新增数据库迁移**（维持 44 个迁移，唯一单头 `0042_wo58_distill_lean_foundation`）。

### 本版变化

- **Pure Harness 旧链路物理切断与多维查账工具扩展（本机只读工具增至 22 个）**：
  - 彻底切断参谋对话中的旧版确定性模板路由与范围拦截，预检通过后统一走 Pure Harness 多轮工具查账，未达证据门槛时自动生成同模式确定性工具账本摘要（Fail-Closed）。
  - 新增受控知识库查询（`query_advisor_knowledge`）、自费活动增量 ROI 核算（`get_roi_analysis`）、商圈洞察（`get_distill_insights`）与销售/厂投返利进度（`get_target_and_rebate_progress`），为盈亏排行补齐门店/单品/客户/区域多维全集汇总（`population_summary`），并彻底补齐列表型与整数分字段的分→元人类化投影与长金额串保真。
- **字段级四域证据链核验引擎（`advisor_evidence.py`）与回答来源溯源面板**：
  - 将参谋所有数字与结论拆分为 `ledger_fact`（本机账本事实）、`knowledge_reference`（行业基准与受控知识卡）、`derived_scenario`（显式假设派生测算）、`hypothesis`（待核业务假设）四域，逐数字绑定主体、账期、单位与正负极性，阻断从历史助手回复、跨门店数字编码或跨工具行数中串数冒充。
  - 加固高影响动作（停供/改现款、调价、组合出货、单品清退五项豁免）与因果断言的前置条件核验；前端对话气泡新增纯 DOM 构建的可折叠「查账依据与溯源」面板，透明展示查询计划、工具采用依据与四项核验状态。
- **专家会员 MCP 服务端实证取参、受控知识卡修复与订阅激活安全加固**：
  - 模型调用 `expert_mcp_*` 时仅允许传封闭业态枚举与显式情景假设，全部企业真实比率（销退率、毛利率、头部退货集中度、应收占月销比，含极端负毛利实数）一律由服务端从本轮已执行的本机只读账本工具实证提取回填，杜绝模型填错或臆造比率。
  - 修复内置 12 张受控知识卡在历史账期下的信号路由与域隔离；会员订阅码远端核销强制校验官方认证主机并执行 64 KiB 流式体积上限与规范 Base64URL 验签，阻断未签名码伪造激活。
- **自费活动增量 ROI 严格三态、终端门店退货排行与 SSE 传输生命周期加固**：
  - `get_roi_analysis` 严格限定「自费活动增量 ROI」唯一口径，缺少活动归属或费用/成本凭证时严守 `NULL ≠ 0` 返回待核状态，绝不用费销比或全公司毛利率替代 ROI；`get_returns_analysis(group_by="store")` 严格关联 `v_canonical_customers(terminal)` 物理剔除二批批发户与冲红单。
  - 新增 `_AdvisorRequestContext` 统一绝对 deadline、ASGI 客户端断连主动中断、有界 SSE 事件队列与绑定岗位视角的 `request_id` 幂等重放保护。

### 下载与升级

- 完整源码包为 `zhuoke-ai-v1.7.14.zip`（含 Windows 启动脚本），另有 `shangmao_bot-1.7.14-py3-none-any.whl`、`shangmao_bot-1.7.14.tar.gz` 与免安装离线演示 `zhuoke-ai-v1.7.14-offline-demo.html`，下载后请对照 `SHA256SUMS.txt` 核验 SHA-256。
- 从 v1.7.13 升级前请先停止旧服务和内置数据库并完成数据备份；本版无新增数据库迁移（若从 v1.7.12 或更早版本跨版升级，请执行 `uv run smb db upgrade` 核对 `uv run smb db current --json` 迁移单头为 `0042_wo58_distill_lean_foundation`）。
- **舟谱用户说明不变**：升级不会重写旧账，缺少交易凭据的历史成本继续标注待核，请按[舟谱历史账升级](START_HERE.md#舟谱历史账升级)在独立空库核对补证包。

## [1.7.13] - 2026-12-19

本版合流上线**「商圈洞察」精益三件套与门店/区域绩效防翻倍看板**、**纯净多轮自然对话参谋（Agent Harness + 18 个确定性只读 MCP 工具 + 新经销专家会员订阅制 MCP）**、**大账套经营预警雷达 50 倍提速（根治 `FORCE ROW LEVEL SECURITY` 下 `HTTP 504` 超时）**，并打通**好帮你 D 系列正向折扣单退货覆盖凭证、原生退货记账成本回冲与存量账套原位补齐**。本版**包含 1 项新增数据库迁移**（`0042_wo58_distill_lean_foundation`，共 44 个迁移，唯一单头 `0042_wo58_distill_lean_foundation`）。

### 本版变化

- **「商圈洞察」精益三件套、业务员手机「顺路三卡」与门店/区域绩效看板升级（迁移 `0042_wo58_distill_lean_foundation`）**：
  - **二批批发户自动隔离与四象限同行缺口对标**：基于单均金额中位数倍数、高频低退与 ERP 原始客户分类三信号自动识别疑似二批批发户并单独隔离，防止批发大单拉偏终端分位数；为真实终端门店计算营收×活跃度四象限与同分层高频商品空白缺口清单（支持老板/运营手工纠偏门店业态并留痕回退）。
  - **零外网节假日与雨雪日异常噪声过滤**：内置离线中国法定节假日表与本地天气标注表（`biz_calendar_notes`，全表 `FORCE RLS`），在进货周期与断货催单判定中自动剥离节前囤货、节后消化与暴雨大雪异常日噪声，有效进货间隔不足 4 次时自动诚实降级为「样本不足」，绝不虚报断货预警。
  - **手机端业务员「顺路三卡」与门店/区域绩效多节点防翻倍守恒**：手机版（`/m`）为一线业务员每日精选不超过 3 张高价值拜访卡（老店催单 + 同行缺口补货建议）并支持现场反馈落库，强制剔除零/负成本及亏损单品且维持 `smb_sales` 零进价/毛利列泄漏；升级门店与区域绩效看板及商圈卖进边界，对共管多节点维度门店执行去重汇总与占比守恒，杜绝跨节点重复计入翻倍。
- **纯净多轮自然对话引擎（Agent Harness）与新经销专家会员订阅制 MCP**：
  - **告别旧版报表老卡与按次扣积分确认条**：参谋对话抽屉全面升级为纯净自然对话气泡，打招呼、日常经营问答与跨轮落地动作追问直接承接多轮上下文，保持多段落与分点原始阅读顺序；自带大模型密钥（DeepSeek / OpenAI 兼容接口 / 本机 Ollama）在显式勾选知情同意后即可免费不限次调用本机 **18 个确定性只读查账 MCP 工具**（全量运行于调用者 `rls_session(..., read_only=True)`，受 `SMB_ZERO_EGRESS=1` 硬锁优先保护）。
  - **专家能力升级为订阅会员制 MCP（`expert_membership_mcp.py`）**：废除按题扣积分与确认条阻塞交互；开通「新经销专家订阅会员」后在有效期内自动为 Agent Harness 额外挂载 **3 个专家会员 MCP 工具**（快消渠道深度诊断、单店保本与货盘保推控清、快消同行健康水位对标），订阅期内不限次按需调用，且外发参数强制执行零隐私脱敏白名单（仅传比率与封闭业态枚举，严禁携带客户名、手机号或单号）。
- **好帮你 D 系列折让退货覆盖解锁、原生退货成本回冲与经营预警雷达 50 倍提速**：
  - 修复好帮你正向 0 数量折扣调整单漏标退货覆盖凭证导致当月净销与门店四象限被锁「待核」的问题；提取 `erp_verified` 独立退货单原生记账退货成本并在周期毛利核算中精确回冲，保留 0 元 0 成本赠品与零库存 `0.00` 货值。
  - **经营预警雷达与导入摘要物化提速**：消除核心大户掉单与团队片区异动在 PostgreSQL `FORCE ROW LEVEL SECURITY` 下的单头红冲关联嵌套全表扫描，改为单次物化红冲集合反连接与哈希连接（5 万行明细账套核心掉单 SQL 耗时由 `~4.4s` 降至 `<0.1s`），并为 `psycopg3` 连接引擎默认配置 `prepare_threshold=None` 消除第 11 次连接复用慢计划抖动。

### 下载与升级

- 完整源码包为 `zhuoke-ai-v1.7.13.zip`（含 Windows 启动脚本），另有 `shangmao_bot-1.7.13-py3-none-any.whl`、`shangmao_bot-1.7.13.tar.gz` 与免安装离线演示 `zhuoke-ai-v1.7.13-offline-demo.html`，下载后请对照 `SHA256SUMS.txt` 核验 SHA-256。
- 从 v1.7.12 或更早版本升级前请先停止旧服务和内置数据库并完成数据备份；升级后执行 `uv run smb db upgrade`，核对 `uv run smb db current --json` 迁移单头更新为 `0042_wo58_distill_lean_foundation`。
- **好帮你存量账套原位解锁说明**：已在 v1.7.11 / v1.7.12 拉过数据的好帮你实例，升级启动数据库后可执行一次 `uv run smb fetch run 好帮你 --days 100 --allow-confirmed-update`（将 `100` 替换为大于等于原拉取天数的窗口），即可在不清空账号与配置的前提下原位补齐售后覆盖凭证与记账成本。
- **舟谱用户说明不变**：升级不会重写旧账，缺少交易凭据的历史成本继续标注待核，请按[舟谱历史账升级](START_HERE.md#舟谱历史账升级)在独立空库核对补证包。

## [1.7.12] - 2026-12-18

本版对**好帮你 D 系列（浙江奋德软件 ERP）只读自动抓取器**进行完整补齐与长历史抗截断加固（从 8 表升级为全 9 表、新增可选 AR 自然账龄/合同逾期与 AP 五档到期节奏无跨档对齐、长历史超页/超时自适应二分切段与 `--resume` 断点续拉）。本版**无新增数据库迁移**（维持 43 个迁移，唯一单头 `0041_wo56_rls_and_ar_guards`）。

### 本版变化

- **好帮你 D 系列抓取器全量补齐第 9 表与资金账龄/到期守恒对齐**：
  - 新增第 9 张标准表 **`inventory_moves.csv`（库存盘盈盘亏/仓库盈亏报表）**：接入 `/api/invoicing/report/storageProfitAndLossReport/search`，自动区分盘盈（`move_kind=adjust, direction=gain`）与盘亏（`direction=loss`），纯内容 SHA-1 生成幂等单号/行号，缺权优雅降级并清理旧表。
  - **应收自然账龄与合同逾期精确对齐（`receivables.csv`）**：输出 `snapshot_scope="full"` 与完整自然账龄/合同逾期列，优先通过可选逐单未核销接口（`customerReceivableBillReport/search`）精确计算 0-30/31-60/61-90/91+ 账龄与 1-30/31-60/61+ 合同逾期，其次按账期配置（`reportPaymentdaysSet/search` + `customerReceivableAnalysis/search`）严格无跨档对齐；凡遇跨界桶非零（如“超过31天”非零）或与期末余额分差不为 0，自动失败闭合留空（`missing`），绝不臆造 0 元桶或破坏分分守恒。
  - **应付到期节奏守恒补齐（`payables.csv`）**：支持可选供应商逐单到期接口（`supplierPayableBillReport/search`）精确拆分 `overdue / due_7d / due_30d / due_later / due_unknown`，并在 `supplierPayableDueReport` 显式核实 `normalAmount == 0` 且 `overDueAmount == payable` 时精确落盘全额已超期；有正常未到期余额且缺逐单到期日时严格留空（`maturity_source=missing`），绝不虚构本周到期 ¥0。
- **长历史零静默截断与断点续拉加固（支持 90 天 / 365 天 / 730 天历史拉数）**：
  - 所有日期分片流水接口（销售、回款、采购、费用、盘盈盘亏）统一升级为自适应二分切段（默认 7 天，遇超页上限 `pagination_truncated`、翻页循环 `pagination_loop` 或 5xx/超时自动递归拆分 `7天 → 3天 → 1天`），新增 `--chunk-days` 与 `--max-pages` 命令行调参。
  - 新增 `--resume` 断点续拉能力（`smb fetch run haobangni` 正式抓取自动启用）：`0600` 原子落盘分片进度、自动剥离全部 PII 与凭据键、异常中断后重跑无缝复用已完成分片、完整跑完后自动清理缓存文件。

### 下载与升级

- 完整源码包为 `zhuoke-ai-v1.7.12.zip`（含 Windows 启动脚本），另有 `shangmao_bot-1.7.12-py3-none-any.whl`、`shangmao_bot-1.7.12.tar.gz` 与免安装离线演示 `zhuoke-ai-v1.7.12-offline-demo.html`，下载后请对照 `SHA256SUMS.txt` 核验 SHA-256。
- 从 v1.7.11 / v1.7.10 升级前请先停止旧服务和内置数据库并完成数据备份；本版无新增数据库迁移，升级后执行 `uv run smb db upgrade` 核对迁移单头保持为 `0041_wo56_rls_and_ar_guards`。
- **舟谱用户说明不变**：升级不会重写旧账，缺少交易凭据的历史成本继续标注待核，请按[舟谱历史账升级](START_HERE.md#舟谱历史账升级)在独立空库核对补证包。

## [1.7.11] - 2026-12-18

本版新增**好帮你 D 系列（浙江奋德软件 ERP）8 表只读自动抓取器**（内置抓取器增至 11 套，其中 6 家一键就绪）、完成 **Windows PowerShell 5.1 / GBK 管道与跨时区东八区营业日兼容加固**，并合流 **AI 参谋第一阶段第 4～9 轮闭世界可靠性封板加固**。本版**无新增数据库迁移**（维持 43 个迁移，唯一单头 `0041_wo56_rls_and_ar_guards`）。

### 本版变化

- **新增好帮你 D 系列（浙江奋德 ERP）只读自动抓取器（`haobangni`）**：
  - 完整注册进统一抓取引擎 `smb fetch`（支持中文别名 `好帮你` / `好帮你D系列` / `奋德` / `haobangni` / `hbn`，归类为 `verified_ready` 一键就绪），自动支持 SHA-1 登录、PUT 3 秒 / POST 60 秒 MD5 `nonce` 签名、`-15001` 令牌过期自动刷新、7 天分片拉取与 HTTP 5xx/429 指数退避重试。
  - 全量覆盖标准 8 表（`sales.csv`、`inventory.csv`、`stores.csv`、`receivables.csv`、`payables.csv`、`payments.csv`、`purchases.csv`、`fees.csv`）与 `summary.json`：自动过滤小计行/期初行/作废收款单，内置官方销售汇总守恒校验、跨日同单号防冲突隔离、移动平均成本 1 分守恒及零库存显式 `0.00` 货值、AP 应付毛额与预付精确守恒（不虚构到期桶）、严格零 PII 剔除（跳过联系人、电话、地址、税号、银行账号），扩展表缺权优雅降级并清理旧表。
  - 同时支持**经销商本机单文件零依赖独立运行**（`python3 fetchers/haobangni/haobangni_auto_refresh.py`，纯 Python 3 标准库内置兜底，终端交互无回显输密码，明文密码绝不落盘、绝不进命令行参数或日志）。
- **Windows 实机兼容性与跨时区营业日加固**：
  - 修复 Windows PowerShell 5.1 UTF-8 管道自带 BOM（`\ufeff`）以及未设 `PYTHONUTF8=1`（默认 GBK/CP936 控制台）时 `--creds-stdin` / `--token-stdin` 解析失败问题，改由 `sys.stdin.buffer` 原生按 `utf-8-sig` → `gb18030` 自动解码，并同步加固 Windows 终端编码安全输出。
  - 统一抓取器与编排层（`auto_fetch.py`、`haobangni_auto_refresh.py`）的默认截数日、快照基准日与 `summary.json` 生成时间为中国北京时间（UTC+8），消除美西等非东八区 Windows 主机截数滞后一天的问题。
- **AI 参谋第一阶段（第 4～9 轮）闭世界可靠性与去过拦截封板加固（ZK1）**：
  - 收口正向结构契约、多模型对抗交叉审计发现、锚定解锁与真闭世界单位/通道/槽位/因果/缓存契约，同步优化实用性去过拦截与机制守卫。

### 下载与升级

- 完整源码包为 `zhuoke-ai-v1.7.11.zip`（含 Windows 启动脚本），另有 `shangmao_bot-1.7.11-py3-none-any.whl`、`shangmao_bot-1.7.11.tar.gz` 与免安装离线演示 `zhuoke-ai-v1.7.11-offline-demo.html`，下载后请对照 `SHA256SUMS.txt` 核验 SHA-256。
- 从 v1.7.10 升级前请先停止旧服务和内置数据库并完成数据备份；本版无新增数据库迁移，升级后执行 `uv run smb db upgrade` 核对迁移单头保持为 `0041_wo56_rls_and_ar_guards`。
- **舟谱用户说明不变**：升级不会重写旧账，缺少交易凭据的历史成本继续标注待核，请按[舟谱历史账升级](START_HERE.md#舟谱历史账升级)在独立空库核对补证包。

## [1.7.10] - 2026-12-16

本版深度加固**数据库跨岗位安全隔离、AI 参谋问答准确性与可靠性、BYOK/云端协议安全、驾驶舱对话交互及官方渠道清单开箱预置**。新增一次数据库迁移（`0041_wo56_rls_and_ar_guards`，共 43 个迁移，唯一单头 `0041_wo56_rls_and_ar_guards`）。

### 本版变化

- **数据库权限纵深与应收逾期完整性护栏（迁移 `0041_wo56_rls_and_ar_guards`）**：
  - 为 `std_ar_snapshots` 与 `raw_documents(doc_type='ar_snapshots')` 新增 `RESTRICTIVE` 行级策略，在 PostgreSQL 内核层物理隔离 `ops` / `scm` 对客户应收快照、账龄与逾期列的访问（仅 `boss / finance / admin` 可见；`smb_sales` 维持独立片区与基础 6 列白名单）。
  - 新增 `ck_std_ar_snapshots_overdue_complete` 守恒与完备性检查约束，自动归类残缺/冲突合同逾期源并确保逾期四档合计不超过应收余额加预收上限；同步收口跨岗位脏点/临期输出脱敏与安全链路边界。
- **AI 参谋时间口径、范围隔离与问数能力全面升级**：
  - **进行中自然月有效截数日**：仅对进行中的当月按上海业务今天与实际可证业务日收束右界，消除未来月末（如当月 31 日）引发的大客户停购天数虚增、未到期批次误判过期报损及日均摊薄；停购老店与临期库存明细补齐最后购货日、批次号、到期日与剩余天数依据；支持中文/ISO/斜杠显式起止日期区间直查。
  - **统一局部筛选与多轮语义补齐**：`warehouse` 在非库存域显式拒答，`working_capital`/`alerts`/`safety_floor`/`expenses` 单店筛选严格隔离他店数据；跨轮切店/切品自动清理残留维度；追问“销售总额、销退、净额如何计算及数据来源”自动继承上轮 30 天时间窗口并输出精确公式与可点样本原单号。
  - **新增高频经营问答与防污染隔离**：纯假设算术与显式“不查真实账本”题零查库、零真实报表覆盖、零积分消耗；未知客户（含无店名后缀）直接澄清不回退全公司汇总；支持双商品/双品类/双门店同口径对比、毛利与费用/退货联合分析、推广方式对比、销售目标达成进度与厂家返利三口径（应收/账面已核/台账实际到账）明确区分。
  - **三轮架构级可靠性白名单**：落地子句级外发/计费否定交集、跨事务日预算锁刷新、超时/5xx 未知单持久化防重、600s 卡片范围时效守卫、库存批次总分对账与全通道闭世界事实/规则复检门禁。
- **BYOK、云端协议与官方激活体验修复**：
  - 修复自带大模型（BYOK）动态占位符提示词、`<think ...>` 属性剥离与本机润色跨逗号/百分比误杀；收紧云端 v2 解密明文与 AAD 一致性、空回包拒收及通道授权隔离（显式选定通道绝不暗换系统网关）。
  - 真实运行环境默认预置官方 Ed25519 验签渠道清单（`https://xinjingxiao.com/zhuoke/advisor-channel-manifest.json`，离线/零外传/测试模式仍零外联），`runtime.env` 白名单同步放行 `SMB_ADVISOR_CLOUD_BASE_URL`，并在激活弹窗清晰呈现配置/网络/验签诊断提示。
- **多端交互与业务引擎收口**：
  - 驾驶舱参谋升级为**一问一卡原地更新**（消除确认后重复弹卡与残留提示）、**老板全局/财务底线等视角独立暂存并恢复会话**（退出登录全清）、修复长回答自动滚动定位偏上。
  - `/v2` 顶部新增统一日期区间条并透传给参谋；手机端 PWA 补齐预警弹窗、外接引导兜底与切页清理不支持筛选；企业微信回调支持 `corp_id` 透传与 `SMB_WECOM_ENCODING_AES_KEY` 离线 AES-256-CBC 解密；What-If 沙盘补锁已确认零明细销售单并准确归类 100% 缺成本状态。

### 下载与升级

- 完整源码包为 `zhuoke-ai-v1.7.10.zip`（含 Windows 启动脚本），另有 `shangmao_bot-1.7.10-py3-none-any.whl`、`shangmao_bot-1.7.10.tar.gz` 与免安装离线演示 `zhuoke-ai-v1.7.10-offline-demo.html`，下载后请对照 `SHA256SUMS.txt` 核验 SHA-256。
- 从 v1.7.9 升级前，请先停止旧服务和内置数据库，完成数据备份并验证可恢复，再用新版执行 `uv run smb db upgrade`，升级完成后核对迁移单头为 `0041_wo56_rls_and_ar_guards`。
- **舟谱用户说明不变**：升级不会重写旧账，缺少交易凭据的历史成本继续标注待核，请按[舟谱历史账升级](START_HERE.md#舟谱历史账升级)在独立空库核对补证包。

## [1.7.9] - 2026-12-15

本版新增**应收账龄分档、应付账款到期节奏与经营资金占用四分量核算**全链路能力，补齐经销商老板最关心的资金占压与现金流到期预警短板。新增一次数据库迁移（`0040_ar_aging_ap_working_capital`，共 42 个迁移，唯一单头 `0040_ar_aging_ap_working_capital`）。

### 本版变化

- **数据库迁移与权限隔离（迁移 `0040_ar_aging_ap_working_capital`）**：
  - 扩展 `std_ar_snapshots`：新增自然账龄 5 档（`0-30 / 31-60 / 61-90 / 91+ / 未知`）、贷方预收 `credit_advance_cents`、合同逾期 `overdue_amount_cents` 与 `aging_source` 及逐分守恒约束；`smb_sales` 仅保留列级白名单，不含应付/进价信息。
  - 新建 `std_ap_snapshots`（`ENABLE + FORCE ROW LEVEL SECURITY`）：应付毛额与预付厂家款分列独立非负、`balance_cents = payable_cents - prepayment_cents`、滚动到期 5 档守恒（已逾期 / 0-7 天 / 8-30 天 / 31 天+ / 缺到期日待核）；`smb_sales` 零权限，`smb_staff` 仅限 `boss / finance / admin`。
  - 为 `raw_documents` 追加 `RESTRICTIVE` 策略 `rls_raw_documents_ap_finance_only`，从数据库层物理隔离应付原始单据。
- **9 表标准包与多厂商 ERP 适配**：
  - 将 `ap_snapshots` 扩充为第 9 张可选标准表，贯通 `standard_package`、`tabular_importer`、通用 `dealer_bundle` 及舟谱/拉卡拉适配器（同步修复舟谱抓取导入金额折算采用 `Decimal ROUND_HALF_UP`）。
  - 升级合成演示账套（`demo-showcase-v1.0.3`），内置完整应收账龄、应付到期与预付厂家款样例，并在降级重升场景具备幂等自愈能力。
- **确定性资金占用引擎与多端集成**：
  - 新增确定性核算引擎 `finance/working_capital.py`：以单全量快照日防止僵尸应收，严格执行四分量守恒 `经营资金占用 = 库存账面价值 + 应收净额 + 预付厂家款 - 应付账款（毛额）`，提供按店/按人/按品与供应商/按渠道/按经营单元 5 维最小经营单元切分与共享池对账。
  - PC 驾驶舱「毛利与应收」页新增纯 DOM 资金占用、Q1 高危账龄与近期应付提醒、自然账龄/合同逾期切换与应付到期节奏组件（支持财务岗局部解锁）；同步接入手机竖屏摘要、离线单文件演示 HTML、本地 AI 参谋 `working_capital` 意图及第 11 个只读 MCP 工具 `get_working_capital_and_aging`。

### 下载与升级

- 完整源码包为 `zhuoke-ai-v1.7.9.zip`（含 Windows 启动脚本），另有 `shangmao_bot-1.7.9-py3-none-any.whl`、`shangmao_bot-1.7.9.tar.gz` 与免安装离线演示 `zhuoke-ai-v1.7.9-offline-demo.html`，下载后请对照 `SHA256SUMS.txt` 核验 SHA-256。
- 从 v1.7.8 升级前，请先停止旧服务和内置数据库，完成数据备份并验证可恢复，再用新版执行 `uv run smb db upgrade`，升级完成后核对迁移单头为 `0040_ar_aging_ap_working_capital`。
- **舟谱用户说明不变**：升级不会重写旧账，缺少交易凭据的历史成本继续标注待核，请按[舟谱历史账升级](START_HERE.md#舟谱历史账升级)在独立空库核对补证包。

## [1.7.8] - 2026-12-15

本版为全栈安全、业财口径与本体诊断深度加固版本，涵盖认证与数据库行级权限、多厂商 ERP 接入脱敏、财务毛利/倒挂/返利/沙盘核算、驾驶舱与行动闭环、AI 参谋与零外传门禁、商贸本体与增长诊断飞轮等全链路问题收敛。新增两次数据库迁移（`0038_audit_remediation`、`0039_wo54_audit_remediation`，共 41 个迁移，唯一单头 `0039_wo54_audit_remediation`）。

### 本版变化

- **认证、代理与数据库权限守卫（迁移 `0038` / `0039`）**：
  - 强化首次初始化 `/setup` 与本机回环 Basic 鉴权边界，阻断无代理头反代或公网 Host 冒充本机；新增统一 ASGI `TrustedProxyMiddleware`，仅在受信任反代 CIDR 下识别代理头与 Cloudflare 源 IP，杜绝客户端伪造 `X-Real-IP`。
  - 改密时在数据库层同步吊销个人只读 API 令牌；收紧业务员片区维度 RLS 辅助函数并消除冗余大表扫描；`/d` 电子回单扣除无明细单头退货红冲并披露退货冲销状态；外网探针与更新器补齐 DNS 内网拦截与解析结果钉扎防 DNS Rebinding。
  - 数据库层强制 `fin_fee_ledger` 净价补贴防双计约束；行动闭环 Level A 全部单据类型与 Level B 观测起点均锚定单条行动自身创建日，阻止以行动前数据提前结案，并允许存量错绑行动正常驳回/过期关闭；严格执行「财务不可向业务员派单」权限边界。
- **财务毛利、倒挂、返利、目标与沙盘统一红冲口径**：
  - 统一部分红冲净额与无明细单头红冲排除口径，覆盖毛利瀑布、活动 ROI、品牌返利三本账、目标毛利、超退检测与历史 What-If 沙盘；消除缺成本红冲行符号抵消正常缺成本行导致的漏锁。
  - 三级倒挂扫描补齐截至日上界（防未来红冲追溯改写历史月）、先按同价层抵扣防盈利行掩盖倒挂行，并对错 SKU/金额/单价超冲 Fail-Closed 拦截；沙盘跨期红冲按当前范围过滤且对非正净销/净成本锁定不虚报 100% 毛利率；费用申领补齐净价标记可清除性与未传字段保留。
- **ERP 接入脱敏、适配器与前端看板加固**：
  - 舟谱状态归一化按词边界防否定词误放行，按 `(doc_no, settlement_no)` 校验状态一致性，并将纯金额折让行与行内常规退货分流（防误删独立退单或双扣退货）；文件名日期区间取截止末日，且 `mtime_fallback` 库存快照不覆盖已有精确快照。
  - 统一舟谱、拉卡拉与离线标准包 PII 脱敏器（NFKC/繁简归一、英文词边界与值域正则掩码）；补齐入库预检外键、`NUMERIC(14,3)` 小数位与重复盘点行校验，缩窄入库异常捕获不把数据库断连误报为坏数据。
  - 驾驶舱、`v2` 与 `radar` 前端静态资源统一纳入 `cockpit_assets_manifest.json` 哈希与 `?v=` 缓存刷新；补齐 V2 全部异步 loader 的请求代际防串台守卫、返利富文本提示转义与单位修正，以及总览/移动端缺失销退率不误显绿色状态。
- **AI 参谋、零外传统一门禁、BYOK 与远端智脑桥**：
  - 统一配置根目录锁、租户目录锁与全局开关的零外传门禁口径（含本地润色、云端资格判断、渠道清单拉取与 MCP/调度器），结构化区分锁来源防误豁免本机代理；BYOK 主密钥改用原子创建、支持密钥文件与 PBKDF2-HMAC-SHA256，并封口阻断 v1 明文降级注入。
  - 强化 Verifier 2.0 数字边界与中文翻番倍数/账期白名单防绕过，优化润色序数与涨跌同义表达兼容；云端与 BYOK 扩展近义词方向与分句建议校验，局部门店/品类问句仍保留全公司未截断红线禁令并跨临时上下文持久化；远端智脑桥补齐可售仓临期快照、费用/倒挂 `as_of` 截止与售点回包本地真值枚举一致性核验。
- **商贸本体、诊断飞轮、滚动回测与跨字段脱敏**：
  - 单值维度基线重导保留有限生效日改派历史，有界区间覆盖自动保留尾段；客户维度连接改用严格时点回退 `LATERAL`；铺货与动销仅净额抵扣窗内原单；滚动回测追踪红冲发生日消除累计部分红冲未来信息泄露；全量重构 9 处诊断/探测相关子查询为预聚合 CTE，并对部分红冲金额超原单截断情形显式披露。
  - 飞轮提案签认严拒空门禁、缺必选自动化门禁或无效回测 ID；回流包导出跳过协议结构固定键并采用词边界匹配短主数据词；自定义模块跨字段脱敏先合并重叠区间再分配占位符，补齐竖线与多分隔符切分 PII 拦截；`smb v2 compile-config` 同步校验实例目录中该租户既有锁文件，防止指向新输出目录绕过安全底线单调守卫。

### 下载与升级

- 完整源码包为 `zhuoke-ai-v1.7.8.zip`（含 Windows 启动脚本），另有 `shangmao_bot-1.7.8-py3-none-any.whl`、`shangmao_bot-1.7.8.tar.gz` 与免安装离线演示 `zhuoke-ai-v1.7.8-offline-demo.html`，下载后请对照 `SHA256SUMS.txt` 核验 SHA-256。
- 从 v1.7.7 升级前，请先停止旧服务和内置数据库，完成数据备份并验证可恢复，再用新版执行 `uv run smb db upgrade`，升级完成后核对迁移单头为 `0039_wo54_audit_remediation`。
- **舟谱用户说明不变**：升级不会自动重写旧账，缺少交易凭据的历史成本继续标注待核，请按[舟谱历史账升级](START_HERE.md#舟谱历史账升级)在独立空库核对补证包。

## [1.7.7] - 2026-12-12

本版包含 v1.7.6 标签中的改动。该标签保留供追溯，未单独发布安装包。请从 v1.7.5 直接升级到 v1.7.7。

### 本版变化

- **统计日期**　修正了按线路汇总时参谋问答底部多显示一天的问题。电脑和手机端的取数说明、回答正文及看板都显示实际计入的最后一天。例如，统计至 9 月 30 日，底部也显示 9 月 30 日。查询范围和金额计算规则保持不变。
- **舟谱销售和退货**　保留原单行号及前导零。文件位置只在本批内使用。同单出现无法区分的重复明细时，整批暂停导入。预检加上 `--evidence-out` 即可在本机生成按组定位的核对清单。
- **历史毛利**　旧舟谱标准包中缺少交易凭据的成本会显示待核。即使原库已有正成本，也不会据此认定毛利或倒挂。独立退货保留退款金额，只有能定位到原销售行且原交易成本已核实时才冲回成本。升级不会重写旧账。
- **问数与财务**　默认范围下询问近 7 天或近 30 天，按最新可见销售日计算，回答和看板显示实际统计末日。年月中的数字不再被误识别为商品编码。费用抓取失败和缺少核销记录时分别提示。
- **Windows 与 WorkBuddy**　首次安装、续装、启动和停库可以分开执行。启动会核对数据库版本并等待网页服务就绪。新版内置数据库可在关闭启动终端后继续运行，请保留看板服务窗口。

### 下载与升级

- 完整源码包为 `zhuoke-ai-v1.7.7.zip`，含 Windows 启动脚本。下载后可对照 `SHA256SUMS.txt` 校验。免安装体验请单独下载 `zhuoke-ai-v1.7.7-offline-demo.html`，离线问答只回放演示样例。
- 从 v1.7.5 升级没有新增数据库迁移，迁移头仍为 `0037_action_evidence`。先停止旧服务和内置数据库，备份并确认可以恢复，再用新版启动。Windows 首次安装中断时先检查状态，已有实例请按升级步骤处理。
- **舟谱用户请先核对成本覆盖范围。** 升级后已核毛利可能减少或显示待核。请从来源方取得真实行号、基本数量与单位、交易总成本或基本单位成本，以及退货对应的原销售凭据。取得新包后另建空库核对，切勿用文件顺序补号、用档案进价补历史或强制覆盖旧单。

[安装与舟谱历史账升级步骤](START_HERE.md#舟谱历史账升级)

## [1.7.5] - 2026-12-12

### 本版变化

- **退货、作废与对账**　补录退货金额会同步更正明细。补到的原单不能静默恢复已作废交易。缺价、估算成本、退货归属不全、控制数有差异时分别提示待核。
- **效期与经营判断**　按批次数量核算临期库存。活动投产按实际范围比较，待审红冲和赠品不计入已确认改善。回款结案核对关联单据与核销证据。
- **参谋与驾驶舱**　日期、品类、商品和门店追问按实际范围取数。没有完整销售证据时不把空白期当成零销售。直接查净销跳过无关的全盘预警分析。
- **预警和手机端**　已处理的历史倒挂不会遮住新损失。不同口径的风险金额分开列示。跟进保存在本机，不会自动通知责任人。

### 下载与升级

- 完整源码包为 `zhuoke-ai-v1.7.5.zip`。免安装演示请单独下载 `zhuoke-ai-v1.7.5-offline-demo.html`，用浏览器打开。离线问答回放预设样例，不查询实时账本或公司知识库原文。
- 从 v1.7.4 升级前，先停止旧服务，备份数据库并确认可恢复，再按部署指南升级。新版本新增两次数据库迁移，完成后应为 `0037_action_evidence`。核对健康检查、关键原单和库存后恢复使用。
- 已录入作废单和批次信息的数据库不能直接降回旧版。降级可能被旧约束阻止，也可能丢失新批次列。恢复旧版应配套使用升级前的备份，并核对升级后新增的业务记录。

## [1.7.4] - 2026-12-09（6 阶段全栈对抗性审计收口 + 开箱运维/认证容错/多端体验全面加固）

- **AI 参谋全线修透（本地 + 云端 + BYOK + 远端大脑 + 自定义看板）**：
  - 放行真实客户/业务员标识中的中文括号、斜杠与内部空格并守住参数绑定与 RLS 隔离；代理/离线异常自动平滑降级本地确定性模板；补全毛利变动瀑布、死货明细、末位排序、全盘体检 8 维口径一致性及短追问上下文继承；云端/BYOK/自定义看板打通止血诊断真库数据、防串台序列锁与缓存原子同步。
- **财务算账与核心动作核验统一口径**：
  - 统一 GP1/GP2、确认退货冲减、连锁总部归集、红冲排除、动作闭环 `Asia/Shanghai` 核验时区及企微/钉钉/MCP 异常透传。
- **10 大 ERP 抓数与导入全链路加固**：
  - 拉卡拉/舟谱/益分销/中科/勤策及导表统一日期/浮点/分钱守恒、防失败覆盖旧文件、分页熔断与 `pending_confirmation -> confirmed` 受控重导。
- **驾驶舱看板、目标毛利与多端前端交互打磨**：
  - 全量商品计算防 `[:20]` 截断、目标弹窗完整回填与搜索防失焦、`0` 单新业务员可见个人目标、手机端主动/强制改密弹窗文案分离与 `/cockpit?desktop=1` 双向切换对齐。
- **新用户开箱装机、认证容错与热更新加固**：
  - 新增 `/readyz` 就绪探针与 503 中文断库/待迁移提示；未登录跳转 `/login`、空库引导 `/setup`、`/d` 浏览器输出中文电子回单、404 页面按需保留 `demo=1`；IP 限流解耦（默认 30 次）并新增 `smb users unlock`、端口/断库/未启动服务 CLI 中文引导与 `xinjingxiao.com` 热更新镜像支持（渲染缓存升至 `v1.7.4`）。

## [1.7.3] - 2026-12-09（Claude Opus 深度红队审计收口 + 财务/核验/时区引擎加固）

- **全面清零降级、限流、过期缓存、BYOK 与失败回退路径的残余积分/扣分数字**：
  - 收口 `cockpit_routes.py`、`cloud_advisor.py`、`cockpit_assets.py`、`ai_advisor.js` 全部边缘路径（含旧版缓存页 409、个人日上限、云端异常回退、自有模型提示与错误映射），杜绝任何「0 积分 / 0 扣分 / 实扣 N 分 / {used}/{cap} 分」透出，并按错误码在本地映射中文提示、不再透传云端旧文案。
- **HTTP 响应彻底零模型标识、零闭源技能名与零旧版缓存泄露**：
  - 在云端解密拼装、同账期缓存命中与 24 小时存库轮询三条路径统一强制清空 `cloud_model_tier`、剥离 `cloud_citations` 中的 `expert_labels` 与 `skill_display_name`（仅保留脱敏计数）、过滤 `industry_framing` 卡片并兜底清洗旧版存库披露，同时升级缓存渲染版本至 `v1.7.3`。
- **同步合入财务与动作核验引擎加固（新增单线迁移 `0035_audit_tz_setup_guards`，共 37 个迁移）**：
  - 统一 GP1/GP2 核算口径、加固动作闭环核验与定时任务调度器，并将数据库触发器核验日期切换至 `Asia/Shanghai` 时区（修复凌晨 00:00–08:00 跨日偏差）且彻底排除演示租户进入生产调度。

## [1.7.2] - 2026-12-09（隐藏行业方法论卡片与逐次对话积分数字，统一升级「专家 / 资深专家 / 专家团」体验）

- **正式安装版与离线演示版全面收口内部方法论卡片暴露**：
  - 正式安装版对话界面与接口默认不再暴露「行业授权参考框架（`industry_framing`）」与云端闭源方法论/技能卡片，仅保留企业自身签认的「公司判断依据」（老板签认规矩、流程基线与已核客户档案）；
  - 电脑版离线演示 HTML 导出脚本（`scripts/export_standalone_demo_html.py`）同步剥离全部 `judgment_context` 与 `role_stance`，确保公开演示产物零方法论原文泄露。
- **隐藏每次对话的「20分 / 50分 / 0分」积分数字，统一改用专家档位提示**：
  - 参谋对话栏、回复气泡徽标、确认条按钮与底部口径说明全面去除逐次积分单价数字，统一采用 **「智能匹配 / 专家团 / 资深专家 / 专家 / 本机直查 / 自有模型」** 清晰分级提示（账户总余额与充值入口仍在顶部余额弹窗中可查，后端计费防重放与安全核算机制保持不变）；
  - 同步升级本机缓存渲染架构号至 `v1.7.2` 并刷新前端清单哈希，旧版缓存自动失效不串台。

## [1.7.1] - 2026-12-08（全盘经营体检综合诊断 + 高精度脱敏信号包 + 防病句回填与多轮聚焦修复）

- **新增 AI 参谋「公司经营全盘体检（`business_health_diagnosis`）」综合诊断意图与统一升级路由**：
  - 老板提问“公司经营主要问题出在哪、为什么不赚钱”等全盘归因问题时，不再误落单一毛利表，一次性拉齐**销售环比、销退率、前台毛利率（含未扣销退口径透明提醒）、期间费用/费销比、应收欠款占比、沉默/流失门店占比、临期/积压/缺货风险与高危预警** 8 维本机确定性体检（全岗位严格遵守 PostgreSQL `FORCE RLS` 与角色本体权限裁剪）；
  - 统一口语路由器与作答意图（收费判据判定为复杂全盘诊断时同步升级本机草稿与信号包），避免“按专家收费却按窄表作答”。
- **全面升级云端/BYOK 脱敏信号包与回填组装（零 PII/零真名/零真实金额红线不变）**：
  - 修复静态净销售误标为 `revenue_yoy`、纯毛利额重复标为 `gross_margin_rate` 与全盘指标误判 `stable` 的缺陷；正确区分负向风险指标（销退率/逾期率/流失率/临期滞销等上升 = 经营恶化），按最严重病灶动态置顶 `topic_codes`，并从本机证据安全抽取匿名品类/门店/商品实体槽位（`CAT_*`/`STORE_*`/`SKU_*`）；
  - 回填短语去除双份冗余金额与重复指标前缀防病句，云端结论自动拆分为加粗首行总结论 + 分条判断，并**保留本机账本核验明细**（毛利三因子拆解、口径提醒、分部与客户明细），不再被云端覆盖丢弃；
  - 打通 `followup_focus` 多轮深挖追问芯片，缓存键升级（`v1.7.1`）并纳入问题维度签名防止同账期不同追问撞缓存；轮询落库升级为条件原子更新防并发双记个人日封顶，禁止把复检失败回退结果写入缓存，前端补齐轮询超时/切换气泡清理与回退透明标识。

## [1.7.0] - 2026-12-08（智能省分口语分流 + 明码标价确认条 + 动态资费与 9 维本地缓存 + 目标与毛利协同模块）

- **新增 AI 参谋「智能省分」口语分流、明码标价确认条与 9 维本地缓存（迁移 `0034_advisor_smart_routing_cache`）**：
  - **零误扣智能分流（`src/shangmao/api/advisor_router.py`）**：默认启用「智能省分（`auto`）」通道；闲聊测试（如「测试」「你好」）、纯查数/名单、软件售后咨询与短追问（如「还有呢」）100% 在本机免费直出（**0 积分**，650 题冻结评测集实测 0 误扣）；
  - **明码标价确认条与 8 要素防篡改凭证**：涉及复杂经营归因、策略破局或达到每日自动扣分封顶的问题，先免费展示本机确定性账本数字，再于气泡底部弹出确认条，清楚标示云端当前动态价格（`确认深度诊断` / `用日常参谋` / `看本机数字就够(0分)`），点击确认才携带 8 要素一次性 HMAC 凭证发起扣分，遇云端阶段调价自动 `409 tariff_changed` 0 扣分刷新价格重新确认；
  - **9 维本地缓存复用（`sys_cloud_advisor_cache`）**：同账期、同角色与同数据范围下重复提问 0 积分秒回；一旦 ERP 同步写入新 `sync_batches`、云端内容纪元变更或管理员调整权限/角色，同事务原子失效缓存（全表 `FORCE RLS` + 硬化 `SECURITY DEFINER` 失效函数）；
  - **AAD v2 强绑定与严格 4 步交付顺序**：端到端加密响应升级为 AAD v2 绑定最终实扣档位与积分（拒绝静默降级至 v1），按「①解密复检 → ②明文落库与写缓存 → ③发送云端 ACK → ④擦除临时私钥」严格顺序交付，重启可自动恢复 24 小时交付期内结果。
- **新增「目标与毛利（`target-profit`）」一期协同模块（迁移 `0033_target_profit_module`）**：
  - 驾驶舱新增第 11 个独立视角「目标与毛利」，支持品牌/业务员月度目标设定、毛利达成率与利润瀑布逐分对齐、月中换人归属预览及五角色权限隔离（新增 3 表全表 `FORCE RLS` + 版本守卫触发器）。
- **静态资源防旧缓存与复杂代理网络兼容加固（含 `v1.6.6` 演进）**：
  - 驾驶舱全面接入 `cockpit_assets_manifest.json` 统一构建哈希（`?v=<build_hash>` + `Cache-Control: no-cache` + Windows 反斜杠路径归一化）与分级 409/微信 X5 防刷新循环保护，彻底消除老版本浏览器脚本缓存卡死；
  - `cloud_advisor` 兼容代理软件开启的 RFC 5180 IPv6 TUN Fake-IP（`2001:2::/48`）并优先 IPv4 固定连接，同时保持私网/回环 SSRF 零放行。

## [1.6.5] - 2026-12-07（云端专家智囊团与 BYOK + 全仓深度安全加固与架构瘦身 + 10 厂商抓数统一层）

- **新增「啄客云端专家智囊团」与安全 BYOK 接入（迁移 `0032_cloud_advisor_and_byok`）**：
  - 驾驶舱 AI 参谋支持按需启用云端专家诊断与积分/自带密钥（BYOK）配置，默认零强制外传、完全可选；
  - 完整强化密钥存储与出网边界（`O_NOFOLLOW` + `fstat` 原子权限校验、IPv6/NAT64/CGNAT SSRF 防护、全量脱敏后出网与 Verifier 2.0 逐数字把关），并优化带符号涨跌幅（如 `+12.5%`/`-3.2pp`）优先方向解析；
  - 新增签名行业认知包消费端验证器（Ed25519 验签、岗位隔离与防回滚/过期拦截），校准 `Verifier 2.0` 常见快消固定渠道术语（如二批商、一批商、一户一策）同时坚守裸数字阻断。
- **全仓深度安全止血与数据不变量加固（迁移 `0031_warehouse_damaged_guard`）**：
  - **安全与权限**：默认开启回环 `HostGuard` 防 DNS Rebinding；Uvicorn 访问日志双脱敏 `sig`/`t` 参数；免 Docker PG 撤销 `smb_app` 宽泛表权并补齐 Windows ACL；改密与强踢下线同步级联吊销个人只读 `sys_api_tokens`；本地隐私脱敏器补齐 8 类新键与 `std_sales_order_actors` 并按 `smb_sales` 权限隔离查询；热更新签名校验严禁环境变量或外部更新源覆写内置官方公钥标识；
  - **数据不变量与热路径优化**：新增迁移 `0031` 在数据库层硬锁残次/退货/隔离仓 `is_sellable = FALSE`（`ck_std_warehouses_damaged_not_sellable`）；预警雷达新增单 SQL 批量例外裁决 `batch_active_process_exceptions()` 消除逐条 N+1 查询，并扩展 `_detect_expired_dead_stock()` 覆盖舟谱/中科/助航/益分销等全部 ERP 标准库存快照过期死货（按 `(仓, SKU)` 细粒度去重、剔除已清零旧快照，对 `ops` 零成本泄露）；
  - **打包完整性**：`pyproject.toml` 随 `.whl` 安装包完整打包 `configs_v2/`、`migrations/` 与 `alembic.ini`，引入统一路径解析 `shangmao/paths.py`，脱离源码目录独立安装亦可直接完成迁移与试跑。
- **10 厂商 ERP 抓数统一层、核心代码结构瘦身与前端/预检修复**：
  - 新增 `fetchers/_shared/fetch_kit.py` 统一全部 10 厂商抓取器的 HTTP 429/5xx 指数退避重试与数字清洗，修复中科 B2B 2×双算、舟谱科学计数法/东八区日期/多日费用二分步长、助航/拉卡拉/益分销翻页与缺成本三态问题；
  - 对四大核心大文件实施分层瘦身并保持 100% 向后兼容：`cli.py`（4,232L→895L 拆出 `cli_cmds/`）、`cockpit_queries.py`（4,778L→648L 拆出 4 个分层模块）、舟谱/拉卡拉/勤策适配器抽取跨厂商公共层 `_common.py`，并加入架构依赖无环棘轮与 SQL 不变量静态门禁；
  - 修复手机端切回经典原单页跳回死循环（`/?classic=1`）、雷达导出 CSV 公式注入防护（`csvSafeCell`）、驾驶舱演示角色切换前 `SMBCharts.disposeAll()` 防 ECharts 内存泄漏、历史 `v1.4.x` 迁移桥接加载本机运行环境，以及 `preflight.sh`/`preflight.ps1` 改探 Zonky PG `maven-metadata.xml`（消除阿里云根路径 HTTP 404 误报）。

## [1.6.4] - 2026-12-07（独立原生 Edge/Chrome CDP 零 F12 自动取牌 + 免填 `/setup` 零表单直达看板 + 零 ConPTY）

- **新增独立非无痕系统原生浏览器 + 本机回环 CDP 自动抓牌（`fetchers/_shared/native_browser_cdp.py` + `fetchers/zhoupu/login_grab_jwt.py`）**：
  - 彻底解决“用户已在普通浏览器登录却无法交出令牌，AI 又反复引导 F12 复制”的断桥体验，并全面兼容禁用 `pywebview`/ConPTY 的 AI 沙箱；
  - `--manual`（`--engine auto|browser` 默认）使用专用 `--user-data-dir` 拉起独立的原生非无痕 Edge/Chrome 窗口（绝不扫描日常 Cookie 库、绝不关闭日常浏览器、绝不用无痕或 `--enable-automation`），通过 `127.0.0.1` 随机空闲端口纯标准库 WebSocket 只读调用 `Network.getCookies`（含 `HttpOnly`），老板登录并拖过滑块瞬间自动捕获 14 天 JWT 并优雅收窗，**零 F12、零复制**；不可用时（`BROWSER_CDP_UNAVAILABLE`）单次熔断回退原生 WebView 或 `--token-stdin`。
- **新增免填 `/setup` 管理员表单、仅本机回环一次性直达入口（`smb open-cockpit` + `/local-enter`）**：
  - `src/shangmao/auth/service.py` 新增 `ensure_local_boss_account()`：尚无活跃管理员时自动生成强密码创建本机 `boss` 账号并将凭据原子 `0600`（`O_NOFOLLOW`）写入 `$SHANGMAO_HOME/local_boss_credentials.json`；
  - `src/shangmao/api/auth_routes.py` 新增严格校验底层 TCP 回环来源的 `GET /local-enter` 与 `POST /api/auth/local-enter`（严格 `X-SMB-CSRF: 1`、非回环硬拒 403、60 秒单次票据消费即作废），配合 `uv run smb open-cockpit --port 8000` 一键在系统原生浏览器自动登录直达 `/cockpit`，彻底免去单机老板手填管理员表单与系统设置。
- **全面非交互化改造 & 更新指南**：`native_browser_cdp` 全程 `DEVNULL` 启动子进程，AI 指南明确禁止临时 ConPTY/伪终端探测脚本与强迫单机老板填 `/setup`。

## [1.6.3] - 2026-12-06（WebView2 白屏 20 秒自动关窗熔断 + `Copy as cURL` 全格式解析 + WorkBuddy 能力边界重写）

- **解决 Windows `pywebview` 静默白屏挂死 10 分钟与沙箱 COM 拦截问题（`fetchers/zhoupu/login_grab_jwt.py` + `src/shangmao/connectors/auto_fetch.py`）**：
  - Windows 端优先显式指定 `gui="edgechromium"`，并使用纯 Win32 `FindWindowW` + `SetForegroundWindow`（零 COM 实例化），规避安全策略对 COM 置顶的拦截；
  - 新增 IE (`mshtml`) 内核秒级熔断（`WEBVIEW_MSHTML_FALLBACK`）与 **20 秒白屏自检自动关窗**（`WEBVIEW_BLANK_SCREEN`），只要登录页未加载或 DOM 为空立刻销毁空白窗并输出 `fallback_hint`，绝不干等 10 分钟；
  - `login_fetcher` / `run_auto_fetch` 完整透传 `error_code` 与 `fallback_hint`，方便 AI 助手一键止损切降级路径。
- **升级 `--token-stdin` 共享解析器（`fetchers/_shared/token_parser.py`），全面支持 `Copy as cURL` 7 种复制格式**：
  - 统一支持 JSON 对象、`Copy as cURL (bash)`、`Copy as cURL (cmd)`（还原 Windows `^"` / `^` 续行转义）、`Copy as PowerShell`、`Copy as fetch`、原始多行 HTTP 头、`document.cookie` 与裸 JWT，并保持过期/缺 `exp` 严格 Fail-Closed 拦截。
- **修复 `SECURITY.md` 版本口径打架并重写 AI 部署指南（照顾 WorkBuddy 等 AI 助手真实边界）**：
  - 将 `SECURITY.md` 当前主线修正为 `1.6.x`（消除与 `2.1.x` 旧编号冲突）；
  - 重写 `啄客AI_项目说明与AI自动部署指南.md`、`AGENTS.md`、`CLAUDE.md`、`START_HERE.md`、`README.md`、`fetchers/README.md`、`fetchers/zhoupu/API_SPEC.md`、`docs/erp-fetch-playbook.md`：彻底去除聊天框收明文密码与模糊“自主破局”话术，升级为 **100% 零聊天密码 + 6 条防卡死边界铁律（禁 `wsl.exe`/Docker、禁 COM 置顶、禁用内置预览面板开 `/setup`/`/cockpit`、单次弹窗白屏立即熔断切原生浏览器 + `Copy as cURL` 或导表）+ 确定性 5 步状态机**。

## [1.6.2] - 2026-12-06（免 F12 非无痕原生弹窗设回第一首选 + 国内镜像全同步）

- **把免 F12 自动取牌设为 #1 首选路径**：
  - 将 `AGENTS.md`、`CLAUDE.md`、《啄客AI_项目说明与AI自动部署指南.md》、《fetchers/README.md》、《fetchers/zhoupu/API_SPEC.md》、《docs/erp-fetch-playbook.md》与《README.md》中零对话登录顺位统一更新为：**首选非无痕 `--manual`（`private_mode=False` 系统原生 Edge `WebView2` / Apple `WKWebView`，老板登录并手拖滑块后自动拿牌拉数，0 次 F12）**；仅若个别环境仍拦截，再兜底切原生 Edge/Chrome/Safari 正常窗口 + `--token-stdin`，持续严禁无痕与 AI 内置浏览器。

## [1.6.1] - 2026-12-06（强制电脑原生非无痕浏览器过滑块硬纪律 + 禁用 WebView2 默认无痕）

- **修复 Windows WebView2 默认开启 InPrivate 无痕模式导致阿里云滑块验证失败**：
  - `fetchers/zhoupu/login_grab_jwt.py` 将 `_login_via_native_webview` / `login_and_grab_jwt` 默认改为 `private_mode=False` 并使用独立非无痕 `storage_path` 目录（含 Windows 中文用户目录自动退避至 `C:\Users\Public\.shangmao-webview\<hash>`），彻底规避 InPrivate 无痕引发的高风险滑块拦截，同时仍用初始 Cookie 快照防串号；
  - 新增 `--open-system-browser` 参数，通过标准库 `webbrowser` 直接唤起电脑原生默认正常浏览器（Edge / Chrome / Safari）配合 `--token-stdin` 导入令牌；并在 `--engine playwright` 分支打印禁止用于滑块的风险提示；
  - 全面更新 `docs/public-agents.md`、`docs/public-claude.md`、`啄客AI_项目说明与AI自动部署指南.md`、`START_HERE.md`、`docs/public-readme.md`、`fetchers/README.md`、`fetchers/zhoupu/API_SPEC.md`、`docs/erp-fetch-playbook.md`：写入硬纪律——**严禁 WorkBuddy 等 AI 内置浏览器、Playwright 或无痕窗口弹 ERP 登录页，必须使用电脑原生非无痕正常浏览器**。

## [1.6.0] - 2026-12-06（全平台免 Docker 便携原生 PostgreSQL 16 · 零管理员权限开箱即跑）

- **免 Docker 便携原生 PostgreSQL 16 引擎（`src/shangmao/db/embedded_pg.py` + `smb db start|stop|status`）**：
  - 彻底移除经销商电脑安装/启动 Docker Desktop 的硬门槛：支持 `windows-amd64`（约 22.5 MB）、`darwin-arm64v8`、`darwin-amd64`、`linux-amd64`、`linux-arm64v8` 五平台官方便携 PostgreSQL 16.16.0 运行时；
  - 优先从阿里云 Maven 公共代理下载（自动回退 Maven Central，并支持 `SMB_PG_BINARY_ARCHIVE` 离线包），固定字节大小与 SHA-256 强校验后再解包，严格拦截 tar 路径穿越与非法链接；
  - 纯 Python `psycopg` 幂等建库并初始化 `smb_app`/`smb_staff`/`smb_sales` 角色与默认权限（完整保留 `FORCE ROW LEVEL SECURITY` 业务员零成本/毛利硬隔离），仅绑定 `127.0.0.1`、不依赖 `psql`、不需管理员/UAC/WSL2/Hyper-V；
  - 针对中国区 Windows 11 深度防坑：中文/非 ASCII 用户路径自动切 `C:\Users\Public\.shangmao-pg\<hash>`、`pg_ctl start` 禁止 PIPE 防子进程挂死、`initdb --encoding=UTF8 --locale=C`、`--pwfile` 0600 临时传密即用即删。
- **可降级 `pgvector` 兼容与体检/预检/部署指南全量升级**：
  - `deploy/pg-init/10_roles.sql` 与 `migrations/versions/0003_knowledge_and_links.py` 改为检测 `pg_available_extensions` / `pg_type` 自动可选启用 `vector(1536)`（无 `pgvector` 时回退 `TEXT`，100% 保留原有 PG+pgvector 环境兼容）；
  - `smb doctor` 不再因为未装 Docker Desktop 报错，改为引导 `uv run smb db start`；`scripts/preflight.ps1` / `preflight.sh` 新增 `aliyun_maven_reachable` 与 `docker_required=false` 字段；双读者部署手册将免 Docker 路径设为默认首选并在 Windows 下载脚本加入 `-UseBasicParsing` 与静默进度条。

## [1.5.1] - 2026-12-06（Windows 11 中文环境开箱热修 + `0030` 零外传脱敏回流审计与 MCP SSRF 加固）

- **Windows 11 中文区域（CP936/GBK）从 0 开箱安装修复（Windows 真机安装验证）**：
  - 将 `alembic.ini` 注释改为纯 ASCII，彻底根除 Alembic 按系统区域编码（CP936）解析时报 `'gbk' codec can't decode` 导致 `smb db upgrade` / `smb doctor` 阻塞的问题；
  - 为 `src/shangmao/api/app.py`（首页 `/` `home.html`）、`api/workbench.py`、`cli.py`、`instance.py` 全部补齐显式 `encoding="utf-8"`（消除无 `PYTHONUTF8=1` 时访问 `/` 返回 HTTP 500 的问题），并新增 AST 回归测试防止遗漏；
  - 修复 `scripts/preflight.ps1` 在普通用户/远程会话下 `disk_free_gb` 误报 `-1` 的问题（改用 `[System.IO.DriveInfo]` 优先探测），并静默 PowerShell 5.1 `Invoke-WebRequest` 的 CLIXML 进度杂音；
  - 修复 `smb doctor` 将合成演示租户 `smb-synthetic-demo` 误判为「业务数据（已接入真实账套）」的问题，并在部署指南补充 Windows Docker Desktop 非交互凭据报错排障指引；
  - 修复 `tests/unit/test_config_layers.py` 外部 `SMB_PG_PORT` 干扰与 `tests/contract/test_phase4_self_learning_flywheel_contract.py` 默认零外传策略锁隔离。
- **知识库双向脱敏回流 Phase 1（`0030_kb_feedback_export_audit`）与 Wave S0 安全加固**：
  - 合入 `0030` `FORCE RLS` 只追加签认台账与默认零外传导出闸（须显式开启 `SMB_KB_FEEDBACK_ENABLED=1` 与策略锁方可执行，含 7 张主档+往来方全量脱敏）；
  - 合入 Wave S0 MCP 零外发硬锁及 `cloud_base_url` SSRF / 强制 HTTPS 校验。

## [1.5.0] - 2026-12-05（五岗位角色本体 + 公司经营判断知识库 + 三本体自运转工作台 + 66 万行大账套 175 倍提速与老版本平滑桥接）

- **五岗位角色本体、公司经营判断知识库与统一出口把关门（`0026_company_judgment_kb` + `OutputVerifier`）**：
  - 将老板、财务、运营、仓配、业务员五大岗位升级为带清晰权责边界、指标主权与跨岗交接协议（`configs_v2/roles/interactions.yaml`）的角色本体，不再只是静态人设；
  - 新增全表 `FORCE RLS` 保护的公司经营判断知识库（`kb_company_judgment_rules` / `kb_company_judgment_revisions`），支持版本留痕、归档与一键回滚，自动按岗位分级注入「啄客AI 参谋」回答；
  - 新增统一出口校验门（`api/output_verifier.py`），在响应发出前强检视角越权、零宽字符/空格混淆敏感词与流程白名单侧漏，保障非财务岗位零毛利/成本/账款泄露。
- **数据 × 组织 × 流程三本体基座、动作先预演后确认与双时间轴防穿越（`0027`～`0029`）**：
  - 新增 5 张 `FORCE RLS` 三本体治理表（`ont_events` 哈希链事件账本、`ont_role_registry`、`ont_process_exceptions`、`std_sales_order_actors` 等）与 `/v2` 三张确认卡（L1 数据体检与员工别名治理、老板特例白名单、门店归属偏差核对）；
  - 所有治理写入动作统一升级为「先在 PostgreSQL 只读事务中干跑预演影响面 → 绑定防篡改令牌确认落账 → 支持成对撤销」闭环，并补齐双时间轴（`business_date × as_known_at`）回溯防未来信息穿越；
  - 严格隔离门店主档归属（`erp_master`）与销售单开单人（`std_sales_order_actors`），重导带门店主档的 ERP 数据包可自动将历史 `legacy_unknown` 归属原地升级为 `erp_master`。
- **66 万行大账套业务员 RLS 提速 175～386 倍 + HTTP 超时熔断保护（`0028` / `0029`）**：
  - 新增 5 个高频复合索引与 5 个 `RETURNS SETOF BIGINT STABLE SECURITY DEFINER` 辅助函数，将 9 张业务单据表与 2 张本体关联表（共 11 条 `smb_sales` 策略）切换为 Hash/Index Semi Join，实测 66 万行大账套业务员查单 SQL 从 **22.5s → 58ms（386×）**、业务员参谋概览从 **154s → 0.88s（175×）**；
  - 移除毛利瀑布冗余总览查询、优化复购周期聚合与单类目预警预演（毛利瀑布 16.7s → 7.8s，预警预演 3.1s → 1.2s）；
  - 全部 37 处只读 HTTP 路由切换为 `http_readonly_rls_session`（默认 10s PG 保护超时，触发 `57014/25P03` 自动返回 HTTP `504` 友好提示），同时后台定时巡检与 CLI 回测不受 10s 误杀，巡检每店独立 savepoint 隔离故障。
- **公开版 `v1.4.0` / `v1.4.1` 平滑升级桥接与两步零盲切迁移门禁**：
  - 新增 `scripts/reconcile_alembic_public_v14.py`（默认只读预检，`--apply` 原子补建 `0023` 五表并将 `0023_v21_sched`/`0024_diag_flywheel` 桥接至主线），配合 `migrations/env.py` 逐迁移独立事务与前置分叉中文指引，确保老版本平滑升级；
  - `0029_sales_rls_source_cutover` 强校验迁移账号与全部 7 个 `SECURITY DEFINER` 函数属主具备 `SUPERUSER` 或 `BYPASSRLS`，并在存在在效 `legacy_unknown` 时安全停在 `0028` 高性能过渡态，杜绝存量业务员盲切；
  - 随本版本同步开放纯本地化、零闭源算法依赖的 `/radar` 老板端售点雷达（AGPL-3.0-only，未配高德企业版 Key 或开启零外发时自动纯本地降级）。

## [1.4.1] - 2026-12-04（68 万行真实拉卡拉大账套全链路压测加固：一键抓数口径修正 + 导入/看板/参谋 3～217 倍提速防爆）

- **修复 `smb fetch run/import-bundle lakala` 一键抓数口径隐患**：
  - `src/shangmao/connectors/auto_fetch.py` 新增按系统路由的 `_convert_bundle_for_spec()`，将 `lakala` 一键抓数与已有目录导入直连拉卡拉专用适配器 `load_lakala_package()`（含 `summary.json` `blocked` 门禁与 wheel 兼容 manifest 发现）；
  - 彻底根除走通用导入器导致的取消单（`order_status_code=8`）漏剔、退后净额与内嵌退款重复扣减、`usable_quantity` 可售库存丢失以及 WMS 生产日期错填在 `expiry_date` 列被误判为过期死货等高危算账隐患，并保持个人隐私列全量剥离。
- **68 万行大账套批量导入提速 4 倍以上（`tabular_importer.py`）**：
  - 将 `raw_documents` 与 `std_sales_order_lines` 的逐行单条 `INSERT` 升级为每批 2,000 行分块 `executemany` 批量写入，实测 68.6 万行真实销售明细导入由 10+ 分钟缩短至 3.8 分钟，全表行对账误差为 `0`。
- **根除 FORCE RLS 下大账套千万级 Nested Loop 慢查询（提速 3.3x～6.6x）**：
  - `diagnosis/people_supply_skill.py`（`_rep_other_active_cnt`）改写为 `rep_stores AS MATERIALIZED` + `period_orders AS MATERIALIZED` 等值 Hash Join，实测单条 SQL 在 `smb_staff` FORCE RLS 下由 2.7s～9.5s 骤降至 15ms（180x+ 提速），带动 66.4 万行实测库「预警雷达」从 19.2s 降至 5.8s、「参谋对话」从 61～91s 降至 15s 内；
  - `api/cockpit_queries.py`（`query_products` 主力 A 类铺货缺口查询）改写为先按 `(store_id, sku)` 预聚合再 Hash Join `canon_terminals`，并按 `top_a_codes` 精准过滤数组聚合，带动「商品与品类页」从 33.5s～53.5s 降至 8.1s。
- **防爆内存保护（`v2_routes.py`）**：
  - `/api/v2/health/safety-floor` 与 `/api/v2/health/master-dirty` 在调用方未显式传 `limit` 时启用 2,000 条安全硬上限并如实返回 `truncated=true` 与真实全量计数（≤2,000 条时行为完全不变），避免大账套单次接口吐出百兆 JSON 导致浏览器或 MCP 客户端卡死（实测 68 万行库主数据体检单包由 311.5 MB 压缩至 1.43 MB）。

## [1.4.0] - 2026-12-04（四层增长诊断 + 持续自学习飞轮 + 日常预警全链路联动 + 参谋对话全面大白话升级）

- **内置四层增长诊断与第 5 个 ERP 原生机制技能（`sales_org_incentive_supply_diag`）**：
  - 围绕快消经销实战痛点，新增「先定性问题与对象 → 同片区参照店大盘排噪 → 动态挑 1～3 个机制技能 → 六维交叉取证 → 保现金/抢增长双路径交老板拍板」只读诊断调度层（`diagnosis/meta_thinking.py`），专门补齐“高应收追责诱发业务员主动控供 / 换人交接断档”排查能力；
  - 接入「啄客AI 参谋」网页对话（支持自由提问“老店为什么不拿货了”，未点名时优先定位停购最久的重点老店）与只读 MCP 第 10 号工具 `run_growth_meta_diagnosis`（业务员严格隔离账款与团队考核）。
- **持久化持续自学习飞轮与 `/v2` 老板进化签认卡（`0024_diag_flywheel`）**：
  - 数据库迁移升级至 `0024_diag_flywheel (head)`，新增 5 张全程 `FORCE RLS` 保护的飞轮台账表（诊断快照、一线三态反馈、7/14/30 天 ERP 客观复购实绩回填、时间切分阈值赛马、规则版本与提案）；
  - 参谋对话窗内置「采纳执行 / 改判填因 / 先忽略」三态反馈条，`/v2` 新增「自学习进化」老板签认卡与一键回滚面板，每周一 07:30 自动跑历史时间切分回测赛马，**绝不自动修改线上规则**，须经老板人工签认方生效且保留一键回滚锚点。
- **四层诊断与校准参数全面接入日常经营预警**：
  - **经营预警雷达**：核心大户掉单卡片自动附加 AI 深度交叉排查结论、大盘参照与防守/进攻提示，自动读取已签认的超期倍数，点击处置同步反哺自学习反馈；
  - **企微 / 飞书 / 钉钉群早晚报**：按老板/财务群与业务群严格分权，同步附带停购排查结论与决策提醒；
  - **每日 08:15 自动巡检与今日要办**：新增老店停购与控供异常待办（≤3 条/天防打扰、幂等落不可变快照）。
- **参谋对话窗全面改写为老板日常大白话（含离线演示 224 格同步升级）**：
  - 清理欢迎页快捷卡片、全部 14 类对话回复、毛利拆解锁定说明、资金风控与账本错漏编号、大盘对照说明里的工程黑话（零 `brand_x_channel` / `locked_*` / `sf_*` / `md_*` / `V2` 等开发术语）；
  - 补齐缺退货单时“本期净销售待核”的白话原因说明并同步展示已确认订单额；离线单文件演示 HTML 矩阵同步扩容至 `4 岗位 × 4 区间 × 14 意图 = 224 格`。

## [1.3.8] - 2026-12-04（全行业 10 套 ERP 抓数总指南 + 舟谱 11 接口字段手册 + 舟谱分页提速 2 倍）

- **新增《通用 ERP 抓数总指南与 8 表标准契约手册》（[`docs/erp-fetch-playbook.md`](docs/erp-fetch-playbook.md)）**：
  - 系统沉淀全仓 **10 套中国经销商常见 ERP / 财务 / B2B / SFA 抓取器**（涵盖直连登录 API、强滑块 SaaS 原生 WebView、老式 ASP.NET/XML、云财务双阶段“抓只读样本→日常纯标库回放”、异步 Excel/CSV 导出桥接、纯内网 C/S 离线导出包）总结为 **6 大通用抓数范式**；
  - 专为 DeepSeek / WorkBuddy / Qwen / GLM 等一线与低等级 AI 模型编写「4 问快速定型决策树 + 6 步新系统适配 SOP + 8 条保命禁令 + 完整 8 表 CSV 字段字典与驾驶舱 10 视角解锁对照表」，大幅降低陌生 ERP 自助对接门槛。
- **新增《舟谱云管家只读接口手册》（[`fetchers/zhoupu/API_SPEC.md`](fetchers/zhoupu/API_SPEC.md)）**：
  - 完整沉淀经真实会话验证的 **11 个舟谱只读接口**的网关域名、鉴权头、请求模板、逐字段映射字典与 **12 条高危避坑清单**，并在全仓 7 份 AI 入口文档（`AGENTS.md`、`CLAUDE.md`、`README.md`、`START_HERE.md`、`docs/for-agents.md`、`fetchers/README.md` 与双读者部署指南）全部打通跳转入口。
- **舟谱拉数默认分页提速 2 倍并加固防服务端页长钳制**：
  - 将 `ZhoupuClient.fetch_paged()` 与命令行 `--page-size` 默认页长从 `100` 升级至 `200`（经 8 个分页接口实测均完整返回 200 条/页，大幅缩短大单量经销商拉数耗时）；
  - 同步在 `fetch_paged()` 中内置防服务端页长上限钳制保护（根据 `total` 与容器回传 `size`/`pageSize` 自动校准止步阈值，且保持请求 `pageSize` 恒定防偏移重叠），兼顾提速与零静默截断。

## [1.3.7] - 2026-12-03（舟谱全业务 6 大只读模块贯通：销退解锁、效期临期、应收/回款、采购、费用与盘点调整）

- **彻底解锁舟谱销退额 / 净销售额 / 退货率与真实出库仓**：
  - 修复舟谱 `/toliman/report/sales/detail` 未退货行返回空串 `""`（非 `null`）导致退货覆盖仍标「待核」的问题；保留 `warehouseName` 映射至出库单真实仓位，不再误标「待核」。
- **一次只读接入贯通 5 大核心经营模块（全部通过 `readonly_guard.py` 运行时守卫）**：
  - **批次库存效期 & 可售库存（临期/过期预警）**：主库存保持 `/toliman/stock/report/query-realtime-stock-search` 移动平均成本 100% 不漂移并补齐 `available_quantity`，同时从 `/toliman/stock/report/query-realtime-stock-batch` 合并正库存批次最早 `expiredDate`，全面点亮临期与过期死货雷达；
  - **客户应收账款快照（`std_ar_snapshots`）**：接入 `/toliman/funds/receipt-note-summary`（`contactType=0` 全客户超集），点亮财务应收 Top 榜与欠款余额；
  - **资金回款与银行到账（`std_payments` + `std_bank_receipts`）**：按 7 天切片接入 `/saas/pro/account/list-account-in-out-detail`，自动合并同单多账户收款并逐笔拆出银行到账与资金手续费，1 分钱精确守恒；
  - **采购单据与采购退货（`std_purchase_orders` + `std_purchase_order_lines`）**：以 `/saas/pro/web/purchase-order-bill/bill-list` 定位有单日期并逐日拉取 `/toliman/report/purchase/summary-new`，100% 精确营业日且跨批幂等，点亮「库存与采购」全视角；
  - **费用支出与仓配盘点调整（`std_fee_items` + `std_inventory_moves`）**：稀疏二分拉取 `/saas/pro/report/expenditure/category-summary` 与按日拉取 `/toliman/stock/adjust/report/summary`（盘盈入仓/盘亏出仓严格满足数据库约束），点亮「费用与投产」及「仓配履约」盘盈盘亏指标；
  - 每个扩展模块均独立 `try/except` 优雅降级，若经办人子账号缺少某项财务/采购权限，仅该区块诚实标「待核」，绝不中断核心销售/库存同步；全部扩展 CSV 统一落 `0600` 权限。

## [1.3.6] - 2026-12-03（舟谱接入数据补齐 + 手机扫码局域网实态检测与傻瓜引导 + 全界面去技术术语）

- **补齐舟谱已抓字段的入库闭环（解锁毛利/退货率/团队人效/仓配履约）**：
  - `dealer_bundle.py` 自动从 `stores.csv`/`sales.csv` 提取业务员归属（`std_assignments`）、从 `stock_time`/`sign_time`/`sign_diff_quantity` 生成出库履约单（`std_deliveries` + `std_delivery_lines`），并补齐 `sales_lines` 营业日覆盖度；
  - `fetchers/zhoupu/import_data.py` 严格区分源接口 schema 显式携带退货键但无退货（JSON `null` → `"0.00"`/`"0"`）与真正缺少退货字段或未知空串（留空），同时保留显式 `0` 元免费赠品（`"0.00"`），解锁净销售额、销退率与毛利/毛利率展示（不再误标「待核」）。
- **修复手机局域网扫码无法连接两大根因，全面改写为经销商傻瓜式引导**：
  - 过滤 `198.18.0.0/15` 代理虚拟网卡（Clash/Surge/Mihomo TUN 假 IP）并按公司 Wi-Fi 常见网段（`192.168.x.x` > `10.x.x.x` > `172.16-31.x.x` > `100.64.x.x`）优先排序，彻底杜绝开启代理软件后主二维码生成不可达假地址；
  - `/api/access/mobile-qr` 与 `/api/admin/remote-access` 新增 `lan_enabled` / `bound_host` / `bound_port` 实时监听状态；本机回环（`127.0.0.1`）模式下不再误导老板扫无效二维码，而是用大白话说明原因并提供「一键复制给 AI 助手，10 秒开通公司 Wi-Fi 扫码」按钮；
  - 外网 4G/5G 扫码页与后台设置全面去术语（隐藏 `cloudflared` / 反向代理细节至技术人员折叠区），改为“数据留在自己电脑 + 一键复制给 AI 助手 3 分钟代办”的傻瓜式流程。
- **全面清理参谋对话窗与 WorkBuddy 接入页技术术语**：
  - 删除「啄客AI 参谋」标题栏「确定性 SQL 核算 · 可选脱敏润色」及底栏开发术语；
  - 底部「连接 WorkBuddy 助手」抽屉全面改写为经销商大白话 2 步接入指南，新增「一键复制给 WorkBuddy（发过去让它自动接好）」按钮，并将远程 `streamable-http` 配置收进技术人员折叠区。

## [1.3.5] - 2026-12-03（舟谱全量库存分页指纹彻底修复 + 7 天浅段切片 + 洁净公开史正式发布）

- **彻底根治舟谱库存 100 条截断最后一道隐患（整页 SHA-256 指纹去重）**：原 `ZhoupuClient.fetch_paged()` 仅截取每页首行按 key 排序后的前 300 字符作为重复页指纹；实测舟谱实时库存接口 `/toliman/stock/report/query-realtime-stock-search` 多字段排序后前 300 字符跨页完全相同，导致第 2 页误判重复而静默丢弃后续全部库存。现改为对整页记录计算完整 SHA-256 指纹，既彻底拉全 2,000+ 条仓库库存，又保留服务端忽略分页参数时的第 2 页防死循环熔断。
- **舟谱长区间销售明细默认按 7 天切段**：结合真实大单量经销商实测（7 天约 7,000+ 明细平稳完结、14 天以上深分页显著变慢且 90 天单查易触发服务端 `PSQLException`），将 `_iter_date_chunks()` 默认步长从 15 天下调为 7 天，大幅提升 30～90 天全量回补稳定性。

## [1.3.4] - 2026-12-03（AI 最高准则「指挥官意图」确立 + 舟谱真账号实战全链路加固）

### AI 自主协作与执行架构升级
- **在全仓 AI 入口确立「最高准则：指挥官意图（Commander's Intent）」**：在 `AGENTS.md`、`CLAUDE.md`、`START_HERE.md` 与《啄客AI_项目说明与AI自动部署指南.md》顶部统一明确四层使命指挥原则——终极业务目标（老板看到真实生意数字且敢用）、优先标准工具箱、现场遇未知状况时的自主评估与破局授权（看真证据、化大为小先通闭环、受控只读适配必经 `readonly_guard.py` + `--dry-run`），以及统一编号的五条安全铁律，充分释放 DeepSeek / WorkBuddy 等一线执行模型的自主解决问题能力。

## [1.3.3] - 2026-12-03（舟谱真实账号实测修复：库存截断根治、15 天自动切段、503/500 重试与实时脱敏进度）

- **彻底修复舟谱库存 100 条静默截断缺陷**：移除 `ZhoupuClient.extract_records()` 将分页参数 `"size"` 误当总条数以及缺 `total` 时将首页面长冒充总数的逻辑，确保全量仓库库存完整翻页拉齐。
- **舟谱长区间 15 天自动切段 + 503/500 指数退避重试 + 实时脱敏进度流**：超过 15 天的销售明细自动按 15 天浅段拉取避免深分页超时与服务端库异常；对 HTTP `429/500/502/503/504`、网络抖动、空体 4xx/5xx 与 HTTP 200 内嵌 500 瞬时报错自动指数退避重试并保持 0.25s 礼貌翻页间隔；`auto_fetch.py` 升级为实时脱敏 `stderr` 进度输出与有界内存缓冲。

## [1.3.2] - 2026-12-03（舟谱系统原生桌面登录窗、常规浏览器 `--token-stdin` 令牌导入与飞书签名误拦修复）

- **系统原生桌面登录窗 + `--token-stdin` 令牌直导**：将舟谱 `--manual` 与默认有界面登录由 Playwright 切换为操作系统原生桌面 WebView 窗口（macOS Apple WKWebView / Windows Edge WebView2），登录由老板亲自完成，程序不注入自动化控制、不改写浏览器指纹，滑块/短信/扫码一律真人操作；同步新增 `--token-stdin` 仅接收老板本人从常用浏览器主动复制交出的 14 天只读令牌（严守 `exp > now` Fail-Closed、CID 字符集校验与原子 `0600` 落盘，绝不扫描浏览器 Cookie 库）。
- **修复飞书业务群签名偶发误拦**：`assert_sales_team_safe()` 剥离严格符合 44 字符 Base64 SHA-256 格式的顶层 `sign` 字段再执行正文敏感词扫雷，避免随机签名字符偶发命中 `gp1`/`gp2` 误杀合法播报。

## [1.3.1] - 2026-12-03（双红队深度审计全面加固：安全隔离、1 分钱守恒、全抓取器路径与只读守卫）

### 安全与公开面彻底加固（P0/P1 全清零）
- **公开仓敏感清理与密钥扫雷升级**：彻底移除历史遗留巡检脚本与旧客户域名/单号/内部编号残留；升级 `scripts/check_public_surface.py` 增补私钥/Token 模式扫描（`PRIVATE KEY`、`ghp_`、`github_pat_`、`sk-`）与完整受限词拦截。
- **彻底消除子进程命令行明文密码与 shell 历史风险**：全面移除舟谱/益分销/好业财的 `npx playwright-cli run-code` 内联密码路径，统一升级为 Python Playwright 内存填表（自动复用系统 Chrome/Edge，无 Playwright 时经 `uv run --no-project --with playwright` 走 stdin 管道自动引导）；新增 `--manual` 零对话密码弹窗模式与 `--creds-stdin` JSON 管道模式；修复勤策 Keychain 写入 `argv` 暴露；所有凭据/令牌文件统一使用原子 `0600` + `O_NOFOLLOW` 写入，异常与日志输出全面脱敏。
- **SSRF、路径穿越与生产 ERP 只读守卫**：新增 `fetchers/_shared/readonly_guard.py`，在会话捕获与重放全链路强制拦截 `PUT/PATCH/DELETE` 与写操作关键词、拒绝 `file://` 与云元数据 IP、恢复拉卡拉与用友 T+ 的 TLS 证书校验；严格校验 `tenant_id` 与 `--host` 白名单；加固管家婆 A8 zip 解压防符号链接与 500MB Zip 炸弹，并新增 `--dry-run`；剥离拉卡拉/中科/益分销标准表中的收件人/联系人 PII。

### 财务确定性与抓取器全链路修复
- **1 分钱守恒与三态口径（`NULL ≠ 0`）**：`dealer_bundle.py` 全面接入与 `zhoupu.py` 同源的 1 分钱守恒打包规则（存在半厘/舍入误差时以 `trade_qty=1, trade_unit_price=amount, base_qty=qty` 确保月度总金额 0 误差且物理动销与成本不失真）；彻底删除舟谱空库存用商品档案假补 `0` 的错误逻辑，保留显式 `0` 库存；禁止把箱/包装进价（`pkgPurchase`/`pkgCostPrice`）混作基本单位成本；缺失营业日期留空计数不再硬塞查询截止日；保留来源订单状态（作废单剔除、待财务确认记 `pending_confirmation`）；内嵌退货补全 `order_line_no`、支持负金额调账与负数退货列；按营业日逐日计算 `sync_batch_coverage` 覆盖度；接入 `summary.json` `contract_status=blocked` 契约门禁与告警透传；实时库存快照默认取 `date.today()`。
- **全抓取器目录隔离与成熟度透明分级**：10 套抓取器全部统一读取 `DEALER_DATA_DIR` / `--out-dir`（绝不写脏 `~/.dealer-data`），修复拉卡拉 `fetch_days` 嵌套、来肯蜂翅零 `requests` 依赖重写、勤策 `--task` 与标准三表桥接；统一 `_meta.jwt_expiry` 过期判定（无有效过期时间 fail-closed 不骗老板）；`smb fetch run` 将数据库短事务延后至抓取完成后打开并显式回滚异常；文档与 `smb fetch list` 诚实分级披露（5 家一键就绪 + 3 家首次抓会话 + 2 家实验性）并统一双轨授权安全说明。

## [1.3.0] - 2026-12-03（内置 10 大 ERP 只读自动抓取器套件 + `smb fetch` 一键登录拉数入库 + AI 顺畅接入协议）

### 10 大 ERP 内置只读自动抓取器套件（`fetchers/` + `smb fetch`）
- **一次性内置 10 家商贸 ERP 自动抓取器并随公开仓发布**：完整内置并净化 **舟谱云管家（`zhoupu`）**、**拉卡拉云掌柜（`lakala`）**、**中科 B2B/龙虾（`zhongke-b2b`）**、**助航 ERP（`zhuhang`）**、**勤策 SFA（`qince`）**、**用友 T+（`yonyou-tplus`）**、**用友好业财（`yongyou-haoyecai`）**、**益分销（`yifenxiao`）**、**来肯蜂翅（`laiken-fengchi`）**、**管家婆 A8（`guanjiapo-a8`）** 全部只读抓取器与本机自助登录/会话捕获工具，支持中英文别名调用，100% 零真实客户信息与零预设凭据。
- **舟谱跨平台双引擎自动登录抓 14 天 JWT（`fetchers/zhoupu/login_grab_jwt.py`）**：优先复用本机 Python Playwright + 系统 Chrome/Edge，自动回退 `npx @playwright/cli`；遇滑块/短信验证码绝不绕过，自动保持可见浏览器窗口交由经办人手动滑过即续跑；仅将 JWT/CID/UID 以 `0600` 写入受控 `token_cache/`，有效期内免重复登录，明文密码绝不落盘。
- **标准三表无损转译器与一键入库闭环（`dealer_bundle.py` + `auto_fetch.py`）**：新增 `smb fetch list / login / run / import-bundle` 命令行工具族，自动串联「登录换令牌 → 分页拉取标准三表 → 单头/明细拆分与显式退货拆分 → 缺成本严格 `NULL` 待核保护 → 多批次库存聚合与残次仓隔离 → 幂等入库本地 PostgreSQL」，直接点亮驾驶舱、手机版、预警雷达与参谋鸟对话机器人。
- **全面改顺公开仓 AI 执行协议（`AGENTS.md` / `CLAUDE.md` / 双读者部署指南）**：消除 AI 助手装完本地环境后推诿“代码没实现”、自写空壳骨架或强逼老板手工导表的卡点，支持给 AI 仓库地址后一键装机、主动询问 ERP 系统与账号密码并经进程环境变量调用 `smb fetch run` 全自动完成拉数入库。

## [1.2.0] - 2026-12-03（内置「啄客AI 参谋鸟」三端确定性对话机器人 + 方案 C 双主题品牌视觉对齐 + 离线演示全量联动）

### 内置「啄客AI 参谋鸟」确定性网页对话机器人
- **PC `/cockpit`、手机 `/m`、业财核验 `/v2` 三端全面接入**：新增 `/api/workbench/advisor/chat` 确定性对话引擎与共享前端抽屉组件（`ai_advisor.js` + `ai_advisor.css`，纯 DOM 零 `innerHTML`、严格 `script-src 'self'` CSP），支持 13 类经营问答意图、直接返回结构化指标卡与可点击中文电子小票，不配任何外部 LLM Key 即可 100% 纯本地确定性秒答。
- **通过两轮独立安全与架构红队复审加固**：严格落实 PostgreSQL `FORCE RLS` + 意图门禁 + 输出文本扫雷三层岗位隔离（运营/仓配/业务员绝对零进价、零毛利、零倒挂金额侧漏）；可选外部模型润色实行二段式零占库连接、强制白名单脱敏与 `PromptSanitizer` + `DataEgressGuard` + `StorePseudonymizer`、零用户原话/零毛利/零成本外发，返回必经 Verifier 2.0 逐数字/ISO 日期/分句方向一致性复核；内置滑动窗口用户/IP 频控（HTTP 429 + `Retry-After`）、并发槽与 15 秒总超时保护。

### 离线演示与岗位隔离闭环升级
- **演示/离线岗位全屏严格同步**：`/api/workbench/alerts` 与 `/api/v2/today-actions` 支持仅限演示模式的岗位焦点同步（正式认证模式严格锁死服务端角色，绝不可提权），切到「运营经理 / 仓配采购」时背景预警中心、AI 晨报、今日要办、侧栏菜单与参谋鸟机器人保持 100% 同口径、零跨岗财务文案泄露。
- **离线单文件 208 格单源矩阵与处置计数联动**：`scripts/export_standalone_demo_html.py` 直接由服务端预计算「4 岗位 × 4 时间区间 × 13 意图」单源矩阵与分岗位预警/待办快照，在离线单文件中点击「已处理 / 派人跟进 / 忽略」后，背景预警雷达与参谋鸟对话回答计数实时同步扣减。
- **演示造数幂等自愈**：修复 `demo.py` 在级联清空客户表后重跑 `seed_demo` 时现场业务事实未自动补齐的边缘问题。

### 方案 C 品牌视觉与深色模式精细对齐
- **全套 8 件参谋鸟矢量标按深/浅主题与尺寸自动联动**：补齐 `logo-mark-micro-{light,dark}.svg` 极小像素优化标，彻底修复深色统一顶栏低对比暗标问题；全站侧栏、顶栏、统一导航栏、手机头栏、悬浮按钮与对话头像按 `<html data-theme>` 实时切换浅/深矢量资产（离线单文件全量内联无破图），深色对话容器统一采用方案 C 作战深蓝（`#0E1628`）与朱砂印红（`#C92A1D`）高对比度用户气泡。
- **完整继承 `v1.1.3` 官方 Ed25519 发布公钥与 `v1.1.2` 零起步装机闭环**：双读者部署指南与 `smb setup-security` / `runtime.env` / `preflight` 体检完全统一。

## [1.1.3] - 2026-12-03（启用公司正式 Ed25519 官方签名公钥，全面打通在线安全热更新验签）

### 安全热更新验签就绪
- **正式替换内置官方 Ed25519 发布公钥（`official-v21-2026`）**：淘汰开发期占位测试公钥，正式写入离线冷存维护公钥（私钥严格离线保管、绝不入库）；客户端 `smb update check/apply` 与 `/cockpit`「📦 看板更新」中心即日起可对官方 GitHub Release 发布的签名 `releases-manifest.json`、`packs-manifest.json`、wheel 安装包与 `.smbpack.zip` 看板包执行端到端真实验签与防篡改校验。

## [1.1.2] - 2026-12-03（WorkBuddy 零起步一键装机闭环 + 后台定时调度接通 + Claude 安全审计全量加固）

### 零起步自装与安全闭环
- **实例运行时安全配置持久化（`smb setup-security` + `runtime.env`）**：新增严格白名单实例运行时加载器（仅读受信任实例目录 `0600` 文件，拒绝仓库目录与符号链接），支持幂等生成随机强数据库口令与 32 字节电子回单签名密钥、原子落盘与 `ALTER ROLE` 连通性验证/失败自动回滚；重开终端或重启电脑后 `smb serve` / `smb doctor` / `smb db upgrade` / `smb mcp-serve` 自动恢复全部运行参数；未配置签名密钥时 `/api/workbench/detail-link` 明确返回 HTTP 503 且不泄露内部环境变量名。
- **企微 / 飞书 / 钉钉早晚报后台定时调度器正式接通**：将 APScheduler 接入 FastAPI `lifespan`（默认关闭，仅非演示/非测试 `smb serve` 显式启动），通过 PostgreSQL 会话级咨询锁（`pg_try_advisory_lock`）保证多进程防重发，新增 `SECURITY DEFINER` 活跃租户发现函数与同日推送幂等索引（迁移 `0023_v21_sched`），补齐 `GET /api/admin/scheduler/status` 观测接口与 Windows `tzdata` 依赖，并移除推送卡片中的 `127.0.0.1` 失效链接回退。
- **首装 `/setup` 局域网防抢注与零枚举加固**：`POST /api/auth/setup` 强制校验底层 TCP 对端必须为本机回环地址（不信任伪造 `X-Forwarded-For`），彻底拦截 `--lan` 模式下同局域网抢注管理员；`/api/auth/status` 严格锁定仅返回 `needs_setup` 与 `demo_enabled`；首次打开 `/cockpit` 自动跳转 `/setup`，且当库内存在唯一真实业务账套时填 `default` 自动对齐至该真实账套。
- **零依赖前置环境体检、公开版 AI 入口与热更新加固**：新增 `scripts/preflight.sh`（macOS/Linux）与 `scripts/preflight.ps1`（Windows PowerShell）只读体检脚本；公开仓库内置面向外部 AI 助手的 `AGENTS.md` / `CLAUDE.md`；WorkBuddy MCP 接入片段升级为 `uv run --directory ... smb mcp-serve --transport stdio` + `SHANGMAO_HOME`（零数据库口令）；热更新支持官方更新域名代理 TUN Fake-IP 窄例外与 `SMB_UPDATE_HTTPS_PROXY` 显式受控代理、升级前 `0600` 流式备份自动兜底容器内 `pg_dump`，以及 `docker-compose.yml` 可配置项目名（默认保持 `shangmao-bot` 向后兼容）。

## [1.1.1] - 2026-12-03（手机竖屏驾驶舱 `/m` 全面升级 UI 2.0：毛玻璃轻顶栏 + 深色建筑风晨报卡 + 浅/深双主题 + 全单色矢量图标）

### 移动端视觉与交互全面拉齐桌面 UI 2.0
- **彻底告别厚重深蓝渐变顶栏与黄框按钮**：`/m` 手机端升级为毛玻璃超薄轻顶栏（同步参谋鸟矢量标）、桌面同款分段式时间胶囊（最近有数月 / 近7天 / 近30天）、极细线筛选按钮与右上角浅/深主题一键切换（与桌面端共用 `smb_cockpit_theme` 主题偏好）。
- **首页重构为桌面同款视觉层次**：一句话经营摘要升级为深靛蓝建筑级 AI 经营晨报卡配高对比纯白「波动归因」入口；全部核心 KPI 卡片去除顶部彩色粗条，统一为克制纯白轻影卡片配语义小圆点；首页预警雷达同步修复与桌面同源的 `/api/workbench/alerts` 实时拉取。
- **全站清零旧版彩色系统表情并全面适配深色模式**：底部 5 格毛玻璃导航栏、「更多」九宫格图标徽章、「我的模块」AI 定制卡片与 WorkBuddy 指引全部升级为纯 DOM 零 `innerHTML` 单色内联 SVG 矢量图标；所有移动端 ECharts 图表（环图、帕累托图、瀑布桥、散点与热力矩阵）及底部滑出抽屉均同步适配浅/深双主题，390px 与 375px 双尺寸实测零横向溢出、零报错。

## [1.1.0] - 2026-12-02（品牌升级「啄客AI」参谋鸟新标 + UI 2.0 现代商业驾驶舱彻底重做 + 深浅双主题与离线单文件升级）

### 品牌与视觉体系重塑
- **正式升级品牌为「啄客AI · 经销商生意洞察管家（新经销旗下AI产品）」并启用参谋鸟矢量新标**：全栈刷新桌面驾驶舱、手机版 `/m`、V2 业财核验 `/v2`、原单工作台 `/`、售点雷达 `/radar`、登录/初始化/扫码页、浏览器 Favicon、文档横幅、AGPL 页脚与部署手册（底层 `smb` CLI、`shangmao` 包名及 PostgreSQL 迁移链 100% 向后兼容）。
- **彻底重构驾驶舱页面骨架（UI 2.0）**：淘汰旧版多层顶栏与底部遮挡条，改用左侧 232px 清爽固定侧边栏 + 顶部 54px 超薄单行控制栏（面包屑 + 分段快捷时间胶囊 + 折叠筛选 + 口径说明气泡 + 浅/深主题切换），全站图标统一替换为单色内联矢量 SVG。
- **首页重构为“老板早会作战台”**：顶部深色建筑级 AI 经营晨报横幅直给大白话一句结论与高对比行动入口；核心指标以「万」规整呈现（悬停看精确到分原值）并配克制语义状态胶囊；首屏左右同屏联动「预警中心（一键派人/已处理/跳视角）」与「今日要办与行动追踪」，实时同步闭环进度。
- **全 11 视角 + 电子小票/归因/V2 抽屉同步适配浅色 / 深色双主题**：默认克制浅冷灰白卡片质感，一键切换深色作战大屏，所有 ECharts 图表、热力图、帕累托图与弹窗同步重绘；新增演示版「老板全局 / 运营经理 / 财务主管 / 仓配采购」四岗视角切换。
- **修复与稳定性加固**：修复 `admin_users.js` 历史分支语法缺陷；不动后端任何 SQL 确定性算账口径与 PostgreSQL `FORCE RLS`；同步升级 `scripts/export_standalone_demo_html.py` 导出 100% 离线零 CDN 单文件演示 HTML（内含 3 套快捷时间快照、295 张可点中文回单、参谋鸟矢量标与深浅双主题）。

## [1.0.2] - 2026-12-02（全驾驶舱视觉留白与对齐深度治理 + 营收流向桑基图/仓配时效/机会门店/周产出矩阵/数据健康体检中心全面重构）

### 核心产品视觉与数据闭环修复
- **总览第 03 节「核心经营板块体检」消灭左侧大片留白并齐平左右高度**：新增「仓配履约达成」「费用与应收健康」2 项确定性体检卡（升级为 6 卡片 3×2 均衡矩阵 + 底部体检摘要条），同步微调右侧铺货达成仪与生命周期环图高度，彻底消除左右高度失衡与底部空洞。
- **总览第 04 节「期间营收与结构流向」根治含退货时空白框**：修正前端桑基图守恒逻辑，在含正常销退冲减的期间仍可精确绘制守恒的「退前毛销售 → 已核销售成本 / 已核毛利一」流向图并在底部透明披露销退与净销（含负毛利或跨口径尾差时自动降级绘制微型损益瀑布桥），同步修复手机端 `/m` 总览；再也不出现空白灰字占位框。
- **「门店与区域」→「仓配发货时效」彻底告别单行空框**：后端新增 `_compute_delivery_timeliness` 实时核算订单出库覆盖率、当日发货率、48h 发货率、平均发货耗时、终端签收完好率、发货时效 4 档分布与分仓签收明细；前端在接入出库单后切换为「已接入出库单 · 实时核算」并完整渲染 4 项时效小卡 + 发货时效柱图 + 分仓签收条 + 跳转仓配核查按钮。
- **「商品动销」→「铺货机会门店」补齐区域/线路并扩展缺主力 A 品机会店**：在 `distribution_and_active_skus` 中补齐默认视角下的门店区域/线路归属（优先维度绑定，次选历史订单线路），彻底消灭 `-` 空白；同时在机会门店卡片中合并展示「未开单唤回店」与「已开单但缺主力 A 类品的高价值机会店」，附历史/期间采购规模与具体缺失品名，左右卡片视觉齐平。
- **「人效排行」→「业务员 × 自然周产出矩阵」彻底消除右半空白**：重构为 `3fr : 2fr` 双栏排布——左侧热力图新增自适应列宽与右侧「期间合计」汇总列（同步点亮周度看板与近 14 日日销热力图），右侧新增「业务员开单率与周度掉单诊断」进度条卡片，100% 饱满对齐。
- **「数据健康」右侧卡片重构为「数据质量体检与同步中心」**：以 4 项数据质量进度卡（核心报表接入率、预置经营场景就绪度、进价与效期完整度、账目口径一致性巡检）+ 已生效本体/维度/箱规/连接器徽章 + WorkBuddy 增量同步指引替代原本大片空白的 3 行文字。
- **去公司名全功能演示版（`demo-showcase-v1.0.2`）全维补齐零空白**：补齐 9 月新开店、真实发货耗时分布、盘点期初基准结存（解锁「单仓盘点与应存差异」真实应存与差异值及中文品名）、过期死货中文品名与生产批号、`route`+`sales_region` 双维度与 8/8 预置场景全就绪，以及 6~8 月冻结快照与 1 笔可追溯跨月反过账差异披露（填满财务页第 03 节左侧卡片）。

## [1.0.1] - 2026-12-02（首页预警统一整合 + 去公司名演示版全视角零缺口补齐 + 零依赖单文件离线演示 HTML 与 Windows/macOS 双平台指南）

### 修复与升级
- **修复首页总览预警拆分成两部分的缺陷**：撤除 PC 驾驶舱总览第 04 节重复的旧版静态预警手风琴，把总览预警彻底统一收口为唯一的「02 经营预警雷达（统一入口 · 数据自动推导）」；同步升级手机版 `/m` 总览优先拉取同源 `/api/workbench/alerts` 统一预警列表。
- **彻底补齐去公司名演示版（`smb seed-demo`）全部数据缺口**：9 月订单 100% 补齐发货交接单与 `ordered_base_qty`（点亮仓配页订/发/签/短缺/履约率全实数）、补齐 8 条 SKU 级费用投产（点亮费用页单品 ROI 排行图与表）、补齐「片区与配送线路」2 级本体维度树与 24 品箱规表（点亮顶部维度筛选框与数据健康维度地图）、补齐 2 条已核实业务现场事实（点亮「经营波动归因」抽屉）及 3 条老板「今日要办」V2 行动卡（告别 `/v2` 首屏空白）。
- **新增零依赖单文件离线演示 HTML 导出工具（`scripts/export_standalone_demo_html.py`）**：一键从演示库抓取全量真实 API 与 100+ 张中文原单回单并内联离线 ECharts 与矢量 Logo，生成单个 HTML 文件——Windows / macOS 双击即开，无需服务器、无需本机 IP、零真实公司名，支持自由切换 10 视角、操作预警闭环、点开中文电子小票及查看 V2 业财抽屉。
- **升级双读者指南为 Windows PowerShell + macOS/Linux 双平台零路径假设版**：彻底消除本机 IP 与跨平台路径歧义。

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
