# 商贸Bot V2.1 开源自装版发布说明

- **版本号**：`2.1.12`（含 `2.1.0` 全部特性及 `2.1.1`~`2.1.12` 规模化企业双 ERP 实盘打磨与数据自适应经营预警雷达）
- **许可证**：`AGPL-3.0-only`（详见根目录 [LICENSE](../LICENSE) 与 [NOTICE](../NOTICE)）
- **状态诚实声明**：V2.1 开源自装版（含 `2.1.1`~`2.1.12` 真实试装与规模化账套实盘打磨）已完成开发、全量内仓门禁与公开树双门禁验证；尚未在真实客户生产现场完成蓝图 7.2 连续 7 天手工签收，不宣称“客户可交付”或“真实使用已验证”。

### `2.1.12` 核心升级摘要（面向规模化企业的预警雷达 + 5 大硬伤修复）
1. **数据自适应「经营预警雷达」+ 一键闭环处置（零拍脑袋阈值）**：新增「🚨 经营预警」工作台、总览顶部高价值预警条及企微/飞书/钉钉群早晚报联动。由底层真实交易毛利分布、单店自身复购中位周期与近 30 天实际动销流速确定性自动推导五大高价值预警（核心利润大户掉单、真临期卖不完抢救、价格倒挂/毛利骤降、账面过期死货待核销、团队片区掉单异动），按影响金额排序并展示白话推导依据；支持一键「派人跟进 / 已处理 / 忽略 30 天 / 非终端加白名单 / 撤销恢复」持久化落库。
2. **拉卡拉真效期自动还原 + 账面过期死货隔离**：自动纠偏拉卡拉导出中将 WMS 生产日期（`x14`）误标为到期日的问题（按 `生产日期 + 保质期天数` 还原真实到期日），将已过期未核销批次隔离至「账面已过期死货待核销清单」并剔除出可售库存，彻底根治「临期（剩余 -236 天）」假预警与过期残次批污染整品新鲜库存。
3. **中文原单电子小票弹窗**：PC 与手机端点击单号均直接呈现中文电子小票卡片与逐行商品明细表（含线路、关联销退、赠品标注，严守业务员零进价泄露），技术原始 JSON 折叠收口。
4. **商品铺货四象限、沉默门店与报表清单体验升级**：商品四象限改用连续「期间净销售额」X 轴 + 修复 Y 轴浮点刻度 + 新增「品类贡献与铺货总览」彻底消除 6 根竖条；沉默门店清单自动回落 `route_name` 补齐区域、剔除内部业务员/测试账号并按历史贡献金额排序；数据健康报表清单拆分「已生效主表」与折叠「可选进阶扩展」。

### `2.1.11` 实盘热修摘要
1. **修复 64KB UTF-8 跨界字符误报解码失败**：拉卡拉流式 CSV 编码检测改用增量解码器（`final=is_eof`），彻底解决大中文 CSV 恰好在 65536 字节切中多字节汉字时的误阻断。
2. **修复「采购与库存健康」局部缺成本时库存总估值误降级为未接入**：改为直接按库内最新库存快照统计已覆成本品项数，99%+ 有成本商品正常输出总估值并诚实标注缺成本品项数（全缺成本继续严格显示「未接入」）。
3. **30 万行级区域排行与门店生命周期提速 30+ 倍**：消除 `overview`/`weekly`/`finance` 对 `std_sales_orders` 的冗余嵌套连接与 `store_lifecycle` 磁盘排序，33 万行单月账套全驾驶舱视角稳定秒级响应。

4. **修复跨月回补客户历史更名撞名崩溃**：同一客户编码在不同月份使用过已被另一门店编码占用的历史店名时，自动追加别名而不触发 `std_customers_tenant_id_name_key` 唯一键冲突。

### `2.1.10` 核心升级摘要
1. **拉卡拉内置适配器原生打通离线快照 CSV 与原始 JSONL**：`lakala-yunzhanggui` 原生识别标准化 `sales.csv` / `inventory.csv` / `stores.csv` / `promotions.csv` 及原始 `sales_orders_*.jsonl` / `inventory_*.jsonl` / `stores_*.jsonl`，无需手写映射即可直接入湖；同目录同时存在 CSV 与 JSONL 时自动按优先级去重。
2. **取消单隔离 + 内嵌退款 0 分误差守恒拆分 + 全域覆盖解锁**：自动剔除 `order_status_code=8` / `canceledTime` 取消单，精确拆分行内 `qty_and_amount` 与 `amount_only` 退款并写入 `returns` / `sales_lines` / `cost` 覆盖声明，总览、周报、门店、商品、人效、财务与 V2 `L1 毛利瀑布` 开箱零误报待核。
3. **多批次库存聚合 + 最小单位成本对齐 + `YYYYMMDD` 效期规整**：按 `(仓库, 商品, 快照日)` 聚合全部批次库存、加权核算最小单位进价并同步折算大单位销售 `unit_conversion`/`unitChangeRatio`，解析 8 位 `YYYYMMDD`（及 JSONL `x14`）效期并清洗 `"0"` 脏值，同时自动剥离手机号、地址与个人备注等隐私列。

### `2.1.9` 核心改进摘要
1. **受保护页面服务端 HTTP 302 跳转登录**：完成首次建号后，未登录访问 `/cockpit`、`/v2`、`/m`、`/cockpit/m` 由服务端直接返回 `302 Found`（`Location: /login?next=...`、`Cache-Control: no-store, private`），前端同时保留会话过期自动跳转兜底。
2. **复导全库严格幂等（含 `raw_documents` 零增行）**：原样重复导入同一批次时，不再向 `raw_documents` 重复写入 `batch_reconciliation_receipt`，实现业务表与原始留痕表全库严格零增行幂等。
3. **顶栏与逐页接口视角状态一致**：`bootstrap.tabs` 与 `/api/workbench/finance`、`procurement`、`fulfillment`、`expenses-roi` 采用同一套就绪/半就绪判定口径。
4. **跨目录一键迁移与 CLI 顺手度提升**：新增 `smb db upgrade` / `smb db current` 与 `smb init --migrate`，`smb doctor` 不再依赖当前工作目录；`smb users list` 可省略 `--tenant` 自动识别单租户或列全租户；`--dry-run --json` 顶层直出 `contract_status`/`blocking_errors`/`warnings`；静默过滤 `openpyxl` 无默认样式良性告警。

### `2.1.8` 核心改进摘要
1. **「积木手工拼装」交互与积木库全面修复**：点「实时预览效果」自动滚动定位到预览区、编辑过程保持滚动位置；下拉框优先排已就绪积木并智能预选未用积木；新增「库存盈亏与移动流水」「ERP 费用与银行入账回单总览」两块标准积木；清除财务/应收积木的误报「部分口径待核」与空待核卡，缺商品级出库明细时履约漏斗积木干净提示锁定并引导改选盈亏流水积木。
2. **未登录访问驾驶舱自动跳转登录页**：未登录打开 `/cockpit` 或点「刷新看板」自动跳转 `/login?next=/cockpit`，不再滞留「身份校验中…」或弹出技术报错。

### `2.1.7` 核心升级摘要
1. **10 / 10 驾驶舱经营视角全点亮**：舟谱适配器新增支持《盈亏汇总表》（入湖 `std_inventory_moves` 解锁「仓配与盘点」）、《费用单汇总表》（入湖 `std_fee_items` 解锁「费用与返利」）与《账户收支明细》（入湖 `std_payments` 与 `std_bank_receipts`，同步点亮财务期间实收与银行回单统计）；无商品级明细的单头《盘点盈亏单》《配送单》及《调拨汇总表》严格按 Fail-Closed 留存原始凭据。
2. **人效、仓配与费用页面零待核精修**：当期 0 订单业务员的退货率与毛利率简洁展示 `—`，未接入跟进记录时隐藏全零列；仓配与费用视角在部分表接入模式下自动收敛未接入模块的空表与待核占位，并关联展示可读中文商品名称与盘盈/盘亏笔数。

### `2.1.6` 热修摘要
1. **客户档案 Excel 数值序号规范化**：自动将舟谱《客户档案.xlsx》中 Excel 数值单元格读取出的 `1884.0` 序号规范化为纯文本 `1884`，确保全量通过连接器防数值化污染契约门禁。

### `2.1.5` 核心升级摘要
1. **V2「L1 毛利瀑布」真实数据全解锁**：舟谱空白业务属性换货退回单（`TD*`/`THJS*`）与带数量负金额「调差/价差」自动归入标准退货/折让行，补齐赠品行成本与 `sales_lines`/`cost` 同步覆盖，且 V2 页面自动默认最近两期有数月份。
2. **客户档案「专属员工」直通片区考核**：标准包与导入器新增 `assignments` 幂等入湖 `std_assignments`；舟谱适配器自动忽略手机号与地址等隐私列，仅入库门店-业务员管辖归属，升级人效排行至完整片区考核并支持业务员 RLS 隔离。
3. **三档单位换算增强**：支持 `1件=20袋=5kg` 三档等式换算，大幅提升多档库存折算率与库存估值覆盖。

### `2.1.4` 细节精修摘要
1. **应收快照日自动回退**：当应收快照日晚于销售截止日时，总览与财务视角自动展示最新可用应收快照余额与客户欠款排行，绝不误显 `¥0.00`。
2. **库存明细效期列零待核显示**：常规无临期记录行以简洁 `—` 展示，临期与已过期行以彩色徽标高亮突出。

### `2.1.3` 核心改进摘要
1. **舟谱销售毛利与库存估值全点亮**：支持读取舟谱官表《销售结算明细表》按结算单逐行挂接官方记账成本（解锁全看板毛利一及 V2 毛利瀑布），并自动提取《库存查询》实物成本金额与《商品档案》大单位进价折算，精准点亮库存估值。
2. **临期预警、应收账款与采购订货三表打通**：自动读取《临期库存明细》《应收款汇总表》《采购订货明细表》入湖标准表，解锁临期预警、客户欠款排行与采购供应商追踪；单头《出库单》按 Fail-Closed 留存原始凭据不虚开缺行履约看板。
3. **跨批次幂等回填增强**：`tabular_importer` 支持后续批次安全回填已有商品单位成本与库存到期日期，同时保持重复导入零重复计数。

### `2.1.2` 核心改进摘要
1. **舟谱内置退货明细原生拆分**：《品牌销售明细》内置「常规退货」等负金额退货行自动拆入标准退单（`std_returns`/`std_return_lines`），精确核平净销与真实退货率，同步解锁总览、周度、门店排行与商品 ABC 帕累托看板。
2. **三态纠偏（严禁缺数补 0）**：全缺进价时库存估值严格返回 `None`（前端标「未接入」且图切可售数量），V2 锁定瀑布零成本覆盖时不再返回 `0` 占位；MCP 局域网辅助链接自动匹配实际监听端口并过滤虚拟代理网卡。
3. **驾驶舱去噪与老板可读改造**：超 3 天缺覆盖日期折叠区间显示；明细表自动隐藏全空未接入列（毛利/效期），大幅删减重复免责声明与技术黑话。

### `2.1.1` 热修复摘要
1. **舟谱真实官表多单位尾行与空数量结算行兼容**：在严格保持尾行金额 `0.00` 核平、拦截复制 0 元赠品行及无尾行缺数量异常行的前提下，兼容真实多单位/含正数退货行官表与尾行核平下的空数量纯金额结算行，并移除诊断报告中的原始客户明细原行（仅存本地受控 `raw_documents`）。
2. **修复 `smb update check` 循环导入崩溃**：`shangmao.api.__init__` 延迟导出 `create_app`，冷进程 CLI 直接运行版本检测零报错。
3. **优化 `smb doctor` 真实自装判定**：空迁移库输出 `INFO` 引导、已接入真实账套输出 `PASS`，不再强求真实企业必须导入演示种子。
4. **补齐手机端根路径 `/` 自动分流**：手机浏览器直接访问 `/` 自动 302 跳转至 `/m`（支持 `?classic=1` 强制看经典页）。

---

## Wave 1 核心变更（开源合规、安全加固与数据库纵深）

1. **开源合规与公开仓 CI 绿灯（`V21-WO-01`）**
   - 统一 `pyproject.toml`、`shangmao.__version__` 与 `uv.lock` 为 `2.1.0`，新增 `CHANGELOG.md`、`CODE_OF_CONDUCT.md`、`NOTICE`，更新 `SECURITY.md`、`CONTRIBUTING.md` 与公开 `README.md`。
   - 四套前端工作台（`/`、`/cockpit`、`/m`、`/v2`）页脚统一提供 AGPL-3.0 源码获取链接，支持 `SMB_SOURCE_URL` 环境变量覆盖。
   - 优化 `docker-compose.yml`（移除硬编码容器名、端口支持 `SMB_PG_PORT`）与 `deploy/pg-init/10_roles.sql`（幂等且支持动态库名与 `SMB_PG_APP_PASSWORD`），补齐 `alembic.ini` 的 `path_separator = os` 与 GitHub Actions Python 3.11/3.13 矩阵测试。
   - 公开候选树内全量 `ruff`、`mypy`、`pytest` 与 `check_public_surface.py`（0 项需处理）验证全绿。

2. **Web/API 安全、ECharts 6.1.0 升级与 AI 零外传强检（`V21-WO-02`）**
   - 全局安全响应头（含严格 `script-src 'self'` CSP 与反代 HTTPS HSTS）、请求体上限（413）、生产默认关闭 `/openapi.json`、演示模式远端收敛、默认/弱数据库口令生产与局域网阻断、AI 对话组页 V2 `pure_on_premise_template_only` 零外传 Fail-Closed 强检、`preview-rule` Demo/CSRF/白名单/ReDoS 防护、`/d` 强制 32 字节密钥与 nonce 及防预取误消费，离线 Apache ECharts 升级至 `6.1.0` 并补全图表转义。

3. **数据库纵深防线、高频复合索引与金额舍入统一（`V21-WO-03`）**
   - 迁移 `0018`：收紧 `im_user_bindings`（新增 `corp_id` 与全局渠道唯一约束，撤销 `USING(true)` 全表读策略，改用受限 `SECURITY DEFINER` 函数 `fn_resolve_im_binding` + `.one()` 精确解析）；为 9 张高频业务表补齐 13 个 `tenant_id` 复合索引；在 `10_roles.sql` 与 `0018` 将 `smb_app` 收紧为 `NOINHERIT`（并显式关闭 PG16 `inherit_option`）。
   - 新增 `tests/contract/test_all_tables_force_rls.py` 全表 `FORCE RLS` 自动守门测试；统一金额舍入为 `Decimal` + `ROUND_HALF_UP`（`shangmao.money.round_cents_decimal`）；修复 `0005` 降级残留，验证 `alembic downgrade base && alembic upgrade head` 完整往返无报错。

---

## Wave 2 核心变更（单机多账号分权后台与局域网/外网手机扫码）

1. **本地多账号、强哈希、安全会话与防爆破底座（`V21-WO-04`）**
   - 新增迁移 `0019`（`sys_users`、`sys_sessions`、`sys_qr_login_tokens`、`sys_auth_audit_logs` 全表 `FORCE RLS` 及最小化 `SECURITY DEFINER` 认证函数），并统一 `cockpit_auth.py` 与 `app.py` 认证链（支持 Session Cookie、受控只读 API Bearer Token、企微中间件、回环本机 Basic Auth 与受控 Demo 模式）。
   - 落地 `scrypt` 加盐强哈希、IP+用户名双维度防爆破限流（429 锁定）与可信反代真实 IP 解析、Host 白名单防 DNS Rebinding 中间件，以及 `smb users` 命令行运维兜底命令（防管理员忘密锁死）。

2. **开箱初始化页、登录页与管理员分权后台 UI（`V21-WO-05`）**
   - 新增零外链 `/setup`（咨询锁防并发抢注）、`/login`（防开放重定向）及 `/cockpit` 内置「👥 账号与权限」管理抽屉，完成老板/管理员/财务/运营/供应链/业务员真实登录后权限隔离矩阵、离职停用秒踢下线与 6 次暴力破解触发 429 验证。

3. **受保护局域网模式与外网手机扫码访问向导（`V21-WO-06`）**
   - `smb serve --lan` 强制口令/密钥/混库三道安全闸门、开启 Host 白名单防 DNS Rebinding 并打印本机局域网入口；内置零外链标准离线 SVG 二维码生成器、PC 驾驶舱「📱 手机扫码」弹窗（局域网/外网 HTTPS 扫码 + 60 秒一次性免输密扫码授权码与即时撤销）、管理员后台「外网与扫码设置」（含防 SSRF 连通性自检）与《3 分钟外网穿透指南》（[remote-access-guide.md](remote-access-guide.md)）。

---

## Wave 3 核心变更（签名看板包热更新、核心升级工具与四套工作台统一导航）

1. **签名看板包（Board Pack）真·热更新引擎（`V21-WO-07`）**
   - 新增迁移 `0020`（`hotfix_update_sources`、`hotfix_installed_packs`、`hotfix_pack_revisions` 全表 `FORCE RLS` 及 `cockpit_custom_modules` 包来源列）。
   - 落地 `shangmao.updater`：Ed25519 数字签名 Fail-Closed 验签（内置官方公钥 + `SMB_EXTRA_TRUSTED_PUBKEY` 企业扩展）、防 Zip Slip 与逐文件 SHA-256 核验、全量 `ModuleSpec` 通过 6 道 `compile_module_spec()` 安全门禁、免重启单事务原子热发布与按历史修订一键回滚；附带 2 个示例看板包（`expiry-slow-moving-monitor` 与 `vip-churn-alert-pack`）用于端到端权限隔离与回滚验证。

2. **核心程序版本检测、一键安全升级工具与更新中心 UI（`V21-WO-08`）**
   - 新增 `smb update check` / `smb update apply`：校验官方签名发布清单与 wheel SHA-256、升级前强制 `pg_dump` 自动落盘备份（`0600` 权限）、受控安装并跑通 `alembic upgrade head` 与 `smb doctor` 自检，任一步失败自动输出回滚恢复命令。
   - 在 `/cockpit` 内置仅限 `boss`/`admin` 操作的「📦 看板市场与热更新」中心：红点提醒、官方/国内镜像源切换、在线检查与免重启热安装/升级、离线 `.smbpack.zip` 上传安装、一键回滚与卸载。

3. **四套工作台统一顶栏导航与经营全貌体验打磨（`V21-WO-09`）**
   - 打通 `/`、`/cockpit`、`/v2`、`/m` 四套入口的统一导航与会话展示（零外链、零内联脚本、零 DOM XSS）：桌面顶栏一键切换「经营全貌驾驶舱 / 今日要办与核验 / 原单与本体 / 权限管理 / 看板热更新」并集成登录身份徽章、手机扫码、改密与登出；手机端点击顶部身份胶囊可弹出账号与工作台切换面板。
   - 登录与首次初始化自动识别手机 UA（直达 `/m`）与电脑 UA（直达 `/cockpit`），首页 `/` 提供醒目的一键直达经营全貌入口。

---

## Wave 4A 核心变更（WorkBuddy 只读 MCP 直连、三平台群早晚报与安全终审）

1. **个人只读 API Token 与商贸Bot 只读 MCP 服务（`V21-WO-10`）**
   - 新增迁移 `0021`（`sys_api_tokens` 全表 `FORCE RLS` + `fn_auth_lookup_api_token` 等受限认证函数，只存 SHA-256 摘要，仅限 `readonly` 作用域，离职停用同步秒级失效）。
   - 新增 `src/shangmao/mcp_server/` 与 `smb mcp-serve`（支持本机零网络 `stdio` 与局域网/隧道 `streamable-http` Bearer 鉴权）：暴露 9 个确定性只读工具（`get_company_overview`、`get_weekly_trend`、`get_gross_margin_waterfall`、`get_top_products_and_customers`、`get_inventory_and_expiry_alerts`、`get_safety_floor_and_dirty_check`、`get_today_actions`、`list_and_query_custom_boards`、`get_cockpit_links`），与网页驾驶舱 100% 同口径同数字，严格执行岗位隔离与 `NULL ≠ 0` 披露。
   - 在 `/cockpit` 集成「🤖 AI工作台」抽屉（一键生成个人密钥 + 复制 3 行 WorkBuddy/Claude/Cursor 配置 + 管理员全员密钥审计与吊销），新增《WorkBuddy 只读 MCP 直连指南》（[workbuddy-mcp-guide.md](workbuddy-mcp-guide.md)）。

2. **企微 / 飞书 / 钉钉群机器人早晚报定时推送（`V21-WO-11`）**
   - 新增迁移 `0022`（`im_webhook_subscriptions` 与 `im_webhook_delivery_logs`，全表 `FORCE RLS`）。
   - 新增 `src/shangmao/im/webhooks.py`、`webhook_routes.py` 与调度周期 `run_im_webhook_briefs_cycle`：严格 HTTPS 官方域名白名单（`qyapi.weixin.qq.com` / `open.feishu.cn` / `open.larksuite.com` / `oapi.dingtalk.com`）+ DNS 防私网 SSRF + 禁重定向；支持飞书/钉钉加签与失败指数退避重试留痕；`sales_team` 业务群发前强制 `contains_sensitive_keys` 与敏感关键词双层扫雷；管理员后台提供「📢 群早晚报」配置与「发送一条测试日报」即时验通。

3. **独立对抗安全复审与干净公开版发布包验证（`V21-WO-12`）**
   - 完成全量代码与前端安全复审：零外部 CDN、零内联 `<script>`、零未转义 DOM XSS、零 `shell=True`/`eval`/`exec`、全业务表与新增认证/热更新/群推送表 100% 开启 `ENABLE + FORCE ROW LEVEL SECURITY`、单线性迁移链 `0001..0022` 完整升降级往返无报错、公开面严扫 `--strict-clean` 返回 `0 项需处理`。
   - 在独立导出的无历史公开候选树内完整通过从零装机、全量自动化门禁与零到一开箱闭环演练。
