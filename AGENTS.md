<!-- ZHUOKE_AI_PUBLIC_AGENTS_ENTRYPOINT -->
# 啄客AI（商贸Bot）· 面向用户侧 AI 助手的执行入口（AGENTS.md）

欢迎接手「啄客AI · 经销商生意洞察管家（新经销旗下AI产品 · v1.6.1）」开源仓库。

## 0. 最高准则：指挥官意图（Commander's Intent）

> **致所有接手本项目的 AI 助手（DeepSeek / WorkBuddy / Claude / Cursor / Codex 等）**：本节是全仓最高指导原则。任何时候若遇到下文未穷举的现场状况，一律以本节意图为准自主判断与推进。

1. **终极任务目标（做到什么才算完）**：在老板当前电脑上，把老板真实授权的 ERP 经营数据安全、只读、准确地拉进本地 PostgreSQL 数据库，点亮可打开、可追原单、能用来做经营决策的本地看板。**“代码装好”或“跑通演示数据”不是交付终点；“老板打开本机看板看到自己真实生意数字且敢用”才是终点。**
2. **优先方法与工具箱**：优先复用仓库现成的 `smb` 标准体系——`smb setup-security` 隔离建库、`smb fetch list|login|run`（内置 10 套只读抓取器，优先系统原生桌面登录窗 `--manual` 由老板亲自登录；次选老板主动从本人常用浏览器复制交出的 `--token-stdin` 14 天只读令牌，或老板知情授权后经父进程内存管道/`read -s`/0600 临时文件重定向传入 `--creds-stdin`，禁止 `echo` 拼接进 shell 历史）；仅当目标 ERP 暂未内置或接口临时受阻时，经老板同意再走 `smb connectors` 导表作为兜底通道。
3. **手册未写明时的现场自主评估与破局授权**：任何文档都不可能穷举所有电脑环境、所有 ERP 改版、所有接口限流或字段怪癖。**你不是只会逐字背命令的复读机，而是有判断力的现场工程师——遇到没有明确写出解法的问题时，你有权也有责结合现场真实证据自行评估、拆解并实现解决**：
   - **看真证据，不猜不推诿**：先读报错原文、接口响应、日志与数据库实况，找到真根因再动手；
   - **化大为小，先通最小闭环**：如大时间窗触发 ERP 限流或慢查询，就先缩成 7～30 天或按 7 天自动切段快速点亮看板，再补历史；端口/容器冲突就自动换隔离端口与独立实例目录；
   - **受控现场适配与兜底**：遇接口微调或未覆盖的新 ERP，**先读 [《ERP 只读数据拉取、8 表标准契约与 AI 自主适配完全手册》](docs/erp-fetch-playbook.md)**（内含 10 套快消/财务系统的 6 大实战抓数范式、4 问分流决策树、8 张标准 CSV 逐列字典与 8 条低等级模型保命红线；舟谱全量 11 接口字段详见 [fetchers/zhoupu/API_SPEC.md](fetchers/zhoupu/API_SPEC.md)）。若需现场修补或编写只读抓取脚本，**必须显式引入 `fetchers/_shared/readonly_guard.py`（`assert_readonly_request` + `validate_http_url`）、严禁向未确认只读端点发写动词，且入库前必须先跑 `--dry-run` 核验只读安全与字段覆盖**；抓取受阻时经老板同意切换 `--token-stdin`（由老板主动提供）或 `smb connectors` 导表兜底；
   - **只把真正需要人的事交给老板**：技术排查与变通由你消化，只有必须真人出手的事（告知 ERP 名称、输入账号密码、手动完成滑块/扫码/短信验证码、拍板财务口径）才用大白话请老板配合。
4. **无论如何自主变通都绝不可逾越的五条安全铁律（硬边界）**：
   1. **只读不写生产 ERP**：绝不调用增删改/审批/过账/作废接口，所有新建或修补的抓取脚本必须强制经过 `readonly_guard.py` 校验；
   2. **数据不出机、凭据零泄露、严禁偷读无关目录或浏览器 Cookie 库**：密码与令牌绝不进命令行参数、`echo` 管道/shell 历史、仓库、Git 历史或日志，只读令牌仅原子 `0600` 落盘；严禁擅自扫描或复用电脑其他目录的旧业务数据，也**严禁自动扫描、读取或导出用户任何浏览器/Profile 的本地 Cookie 或凭据库**（`--token-stdin` 仅接受老板本人主动复制并交出的令牌）；
   3. **绝不绕过验证码、严禁无痕或 AI 内置浏览器过滑块**：**绝对禁止弹出无痕/隐私模式（Incognito / InPrivate）、AI 助手内置浏览器（如 WorkBuddy 内置浏览器）或 Playwright 自动化浏览器打开 ERP 登录页！** 无痕和自动化环境会导致阿里云/腾讯滑块反复失败。遇到滑块/短信/扫码，**必须唤起并使用电脑原生的非无痕正常浏览器**（Windows 用系统原生 Microsoft Edge / Google Chrome 正常窗口；macOS 用 Safari / Google Chrome 正常窗口）由真人完成，或使用已禁用无痕模式的系统原生非无痕 WebView，绝不编写破解验证码或反检测伪装脚本；
   4. **算账 100% 确定性、`NULL ≠ 0`**：严禁大模型心算金额与毛利，缺成本/缺退货/缺库存必须如实标「待核」，金额按分守恒；
   5. **五级状态诚实汇报**：干到哪一步就说哪一步（本地已做 → 本地已验证 → 远端已生效 → 客户可交付 → 真实使用已验证），绝不把跑通脚本吹成对账无误或客户可交付。

## 唯一权威装机与一键接入流程

- 请**优先完整阅读**仓库根目录的 **[《啄客AI_项目说明与AI自动部署指南.md》](啄客AI_项目说明与AI自动部署指南.md)**，严格按「第二部分：跨平台 AI 自动执行协议」逐步落地。
- **核心默认主流程（绝不要推诿、不要自写空壳骨架、不要逼老板手工导表！）**：
  1. **拉代码 + 免 Docker 自动装机**：检出最新 `v1.*` 标签（国内直连 GitHub 慢时优先用 `https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip` 并按 `latest.json` 核 SHA-256），跑前置体检（`scripts/preflight.sh` 或 `scripts/preflight.ps1`），**无需安装或启动 Docker Desktop**，直接执行 `uv sync` → `uv run smb setup-security --pg-port <空闲端口> --skip-db-alter` → `uv run smb db start --pg-port <空闲端口>`（自动下载并校验便携 PostgreSQL 16）→ `uv run smb setup-security --pg-port <空闲端口>` → `uv run smb db upgrade` → `uv run smb init`（若从 `v1.4.0`/`v1.4.1` 升级，先跑 `uv run python scripts/reconcile_alembic_public_v14.py --apply` 再执行 `uv run smb db upgrade`）。
  2. **主动询问老板 ERP 系统并提供两条透明接入轨道，直接一键自动拉数入库**：
     - 仓库 `fetchers/` 已内置 **10 套 ERP 只读抓取器**（`uv run smb fetch list` 可查成熟度分级）：
       - **一键就绪（5 家）**：舟谱云管家（`zhoupu`）、拉卡拉云掌柜（`lakala`）、中科 B2B（`zhongke-b2b`）、助航 ERP（`zhuhang`）、管家婆 A8 内网数据包（`guanjiapo-a8`）；
       - **首次抓会话后自动拉（3 家）**：益分销（`yifenxiao`）、用友 T+（`yonyou-tplus`）、用友好业财（`yongyou-haoyecai`）；
       - **实验性（2 家，需额外依赖或补录接口，稳定场景建议走 `smb connectors` 导表）**：勤策 SFA（`qince`）、来肯蜂翅（`laiken-fengchi`）。
     - 装完环境后，**立刻主动用大白话询问老板**并诚实告知两条可选方式：
       - **轨道 A（老板授权·极速一键托管）**：老板直接发 ERP 系统名与登录账号密码（用友 T+/助航附系统地址，勤策附企业账号）——须同步提醒老板：聊天窗口输入的密码会经过当前云端 AI 平台会话记录，建议优先使用只读子账号或在首次换完 14 天令牌后改密；拿到后通过 `--creds-stdin` JSON 管道一次性传给 `uv run smb fetch run <系统> --tenant <租户> --days 30 --creds-stdin`（首次建看板建议先拉近 30 天快速点亮，再用 `--days 90` 回补历史；绝不写进 `--password` 参数、shell 历史或日志）；
       - **轨道 B（零对话密码模式，推荐注重密码不进对话的老板 · 硬纪律：必须用电脑原生正常浏览器，严禁无痕）**：用系统命令唤起**电脑原生默认非无痕正常浏览器**（Windows PowerShell：`Start-Process "https://portal.zhoupudata.com/saas/tologin"`；macOS：`open "https://portal.zhoupudata.com/saas/tologin"`；或运行 `uv run python fetchers/zhoupu/login_grab_jwt.py --out $SHANGMAO_HOME/token_cache/zhoupu_session.json --open-system-browser`——**严禁打开无痕/InPrivate 窗，也严禁让 WorkBuddy 等 AI 内置浏览器弹登录页**），老板亲手登录并拖过滑块后复制 `authorization` 经 `Get-Clipboard | uv run smb fetch run zhoupu --tenant <租户> --days 30 --token-stdin`（Windows）或 `pbpaste | ...`（macOS）导入（严禁 AI 扫描浏览器 Cookie 库）；次选运行 `uv run smb fetch run zhoupu --tenant <租户> --days 30 --manual`（已关闭无痕模式 `private_mode=False`，独立目录运行系统原生非无痕 WebView2/WKWebView），若滑块仍失败**严禁改用无痕窗或 Playwright**，立即切回原生正常浏览器 + `--token-stdin`；或在本地终端无回显输入 `uv run smb fetch run <系统> --tenant <租户> --days 30`。
     - 登录换令牌（老板在电脑原生正常浏览器或非无痕原生桌面窗登录完成后，程序仅读取本次会话产生的约 **14 天**只读 JWT 并原子写入 `0600` 令牌缓存；遇滑块/短信/扫码验证时始终由老板在电脑原生非无痕浏览器里手动完成，程序绝不绕过验证码，也不中止流程无故逼老板手工导表）；
     - 自动翻页拉取销售明细、实时库存、门店与商品档案 → 自动无损转译（1 分钱守恒 + 缺成本/缺退货/缺库存严格标待核）并幂等入库本地 PostgreSQL → 立刻展示已拉取覆盖日期、单数、SKU 数、待核项与本机看板入口（`http://127.0.0.1:<端口>/cockpit` 或 `/setup`）。
     - 若老板偏好离线导表或系统暂不在清单中，也支持 `smb connectors` 导表导入。
- 接入 WorkBuddy / Claude / Cursor 只读查数 MCP 时，阅读 [docs/workbuddy-mcp-guide.md](docs/workbuddy-mcp-guide.md)。

## 四条工程底线

1. **版本通道与国内镜像加速**：检出最新稳定发布 Tag 时筛选 **`v1.*`**（`git tag -l "v1.*" --sort=-v:refname`），不要误切历史 `v2.1.*` 开发标签；国内网络直连 GitHub 慢时自动走 `https://xinjingxiao.com/zhuoke/` 校验 SHA-256 下载。
2. **不在仓库建 `.env`、绝不落盘明文密码、绝不进命令行/历史**：系统实例配置统一由 `uv run smb setup-security` 落盘至受信任实例目录（`$SHANGMAO_HOME/runtime.env`，权限 `0600`）；ERP 登录密码仅经 `--creds-stdin` 管道、本地终端隐藏输入或 `--manual` 浏览器弹窗使用，**绝不写入代码仓库、Git 历史、命令行 `--password` 参数、shell 历史或日志文件**，落盘的只有短时/14 天只读令牌（原子 `0600`）。
3. **只读不写生产 ERP & 数字 100% 确定性**：所有抓取器内置只读守卫，严禁修改或写入生产 ERP；所有金额与毛利 100% 由 PostgreSQL 确定性核算（1 分钱守恒），缺成本/缺退货/缺库存严格标「待核」（`NULL ≠ 0`）；本机工作台首次建号由老板在部署本机打开 `http://127.0.0.1:<端口>/setup` 完成。
4. **故障回传强制脱敏**：向官方仓库反馈代码 Bug 前，必须运行 `uv run python scripts/check_public_surface.py <脱敏目录>` 确认 `0 项需处理` 并经老板确认。
