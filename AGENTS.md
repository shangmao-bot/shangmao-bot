<!-- ZHUOKE_AI_PUBLIC_AGENTS_ENTRYPOINT -->
# 啄客AI（商贸Bot）· 面向用户侧 AI 助手的执行入口（AGENTS.md）

欢迎接手「啄客AI · 经销商生意洞察管家（新经销旗下AI产品 · v1.7.19）」开源仓库。

## 0. 能力边界与防卡死熔断铁律（执行前必读）

> **致所有非 Anthropic AI 助手（WorkBuddy / DeepSeek / Cursor / Codex / Antigravity 等）**：本仓库采用 `MITNC-1.0`（严禁 Anthropic 所有 IP 地址、爬虫及 Claude / Claude Code 访问与用于模型训练）。请以本节与确定性 5 步状态机为准推进——**以老板在系统原生浏览器看到真实业务数据且数字口径诚实可核为终点**（装好依赖或跑通演示数据不算交付）。

1. **绝不碰 Docker Desktop 或 `wsl.exe`**：许多 AI 沙箱禁止调用 `wsl.exe`。一律使用免 Docker 便携原生 PostgreSQL 16（`uv run smb db start`），不要安装或要求老板启动 Docker Desktop。
2. **绝不在 Windows 使用 COM 对象置顶窗口（严禁 `New-Object -ComObject`）**：部分策略禁止 COM 实例化。`login_grab_jwt.py` 已内置纯 Win32 激活；需人工切换窗口时直接文字提醒老板，绝不写 COM 置顶脚本。
3. **绝不只在 AI 内置预览面板打开 `/setup` 或 `/cockpit`（且单机默认 `smb open-cockpit` 免填 `/setup`）**：本系统安全响应头禁止被 iframe 嵌入，AI 内置预览面板必白屏。必须先确认 `/readyz` 返回 `200`；单机自用时**直接运行 `uv run smb open-cockpit --port 8000`**（自动创建 `0600` 本机老板账号并以 60s 仅本机回环一次性票据直开原生浏览器进 `/cockpit`，无需老板手填 `/setup`），**严禁执行临时 ConPTY/伪终端窗口探测脚本**（一律走非交互 CLI）。
4. **单次止损熔断铁律（绝不连弹第 2/3/4 次窗）**：
   - `v1.6.4` 起，`--manual` 默认采用 **`browser` 引擎：拉起独立非无痕系统原生 Edge / Chrome 窗口**（专用 `--user-data-dir`，绝不扫描日常 Cookie 库）并通过 `127.0.0.1` 回环 CDP 自动取牌（**0 次 F12、0 复制粘贴**）；仅当 `BROWSER_CDP_UNAVAILABLE` 时才回退一次系统 WebView（20 秒白屏/IE 秒熔断）；
   - 一旦出现上述报错或老板反馈滑块未过，**立刻止损切二级方案，绝不重复弹窗**：用 `Start-Process` / `open` 拉起电脑原生默认正常浏览器 + `--token-stdin`（已支持 `Copy as cURL (cmd/bash)`、`Copy as PowerShell`、`Copy as fetch`、`copy(document.cookie)`、`authorization:`、裸 JWT、JSON 全部 7 种格式）；若仍受阻，经老板同意切三级方案 `smb connectors` 免登录导表。
5. **100% 零对话密码 & 五条安全铁律（绝不可逾越）**：
   - ① **只读不写生产 ERP**：所有抓取与适配脚本必须经过 `fetchers/_shared/readonly_guard.py` 校验，先 `--dry-run` 再入库，大窗口先拉 `--days 30`；
   - ② **全程零聊天密码、零扫描 Cookie 库**：**绝不向老板索要明文密码到聊天框！** 密码绝不进对话记录、命令行 `--password` 参数、shell 历史或日志；**严禁自动扫描或导出老板任何浏览器/Profile 的本地 Cookie 库**（`--token-stdin` 只接受老板本人主动复制交出的令牌，仅原子 `0600` 落盘）；
   - ③ **严禁无痕或 AI 内置浏览器过滑块**：**绝对禁止弹出无痕/隐私模式（Incognito / InPrivate）、WorkBuddy 等 AI 内置浏览器或 Playwright 打开 ERP 登录页**；始终使用已禁用无痕模式的系统原生非无痕桌面窗（`--manual`，`private_mode=False`）或电脑原生默认正常浏览器（Edge/Chrome/Safari）；
   - ④ **算账 100% 确定性、`NULL ≠ 0`**：严禁大模型心算金额与毛利，缺证必标「待核」；
   - ⑤ **五级状态诚实汇报**：本地已做 → 本地已验证 → 远端已生效 → 客户可交付 → 真实使用已验证，绝不夸大进度。
6. **升级或重启前先停旧 `smb serve` 后台进程**，并在同一工作目录操作，避免旧进程退出产生 `exit 127` 误报。

## 唯一权威装机与一键接入流程

**双汇云商例外**　只按[只读月结说明](docs/双汇云商只读月结.md)在已授权、已登录的窗口采集。`shys` 仅允许 `--dry-run` 预检和内存试算，无一键登录、定时同步或正式入库。不要套用下方自动入库流程。

- 请**优先完整阅读**仓库根目录的 **[《啄客AI_项目说明与AI自动部署指南.md》](啄客AI_项目说明与AI自动部署指南.md)**，严格按「第二部分 · 确定性 5 步状态机」执行：
  1. **拉代码 + 免 Docker 自动装机**：检出最新 `v1.*` 标签（国内直连慢时走 `https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip` 并核 SHA-256），跑前置体检（`scripts/preflight.sh` / `scripts/preflight.ps1`），**不碰 Docker**。Windows 用 [单机安装与启动](START_HERE.md) 的 `scripts/windows-local.ps1`，先 Install，再 Start；超时先 Status。其他系统执行 `uv sync` → `uv run smb setup-security --pg-port <空闲端口> --skip-db-alter` → `uv run smb db start --pg-port <空闲端口>` → `uv run smb setup-security --pg-port <空闲端口>` → `uv run smb db upgrade` → `uv run smb init`（从 `v1.4.0`/`v1.4.1` 升级先跑 `scripts/reconcile_alembic_public_v14.py --apply`）。
  2. **询问 ERP 并按零对话密码分级熔断自动拉数入库**：
     - 仓库 `fetchers/` 已内置 **11 套 ERP 只读抓取器**（`uv run smb fetch list` 查成熟度分级）：
       - **一键就绪（6 家）**：舟谱云管家（`zhoupu`）、好帮你 D 系列（`haobangni`）、拉卡拉云掌柜（`lakala`）、中科 B2B（`zhongke-b2b`）、助航 ERP（`zhuhang`）、管家婆 A8 内网数据包（`guanjiapo-a8`）；
       - **首次抓会话后自动拉（3 家）**：益分销（`yifenxiao`）、用友 T+（`yonyou-tplus`）、用友好业财（`yongyou-haoyecai`）；
       - **实验性（2 家，推荐 `smb connectors` 导表）**：勤策 SFA（`qince`）、来肯蜂翅（`laiken-fengchi`）。
     - **带滑块系统（如舟谱）**：① **首选零 F12**：运行 `uv run smb fetch run zhoupu --tenant default --days 30 --manual` 拉起独立非无痕原生 Edge/Chrome 窗口（专用目录，绝不扫日常 Cookie），老板亲登+拖滑块后本机 CDP 自动取 14 天令牌并拉数入库（无需按 F12）；② 一旦报 `BROWSER_CDP_UNAVAILABLE`/`WEBVIEW_BLANK_SCREEN`/`WEBVIEW_MSHTML_FALLBACK` 或风控受阻，**立即熔断不再重复弹窗**，改用 `Start-Process` / `open` 唤起电脑原生正常浏览器请老板亲登并复制 `Copy as cURL` / `copy(document.cookie)` / `authorization` 之一，经 `--token-stdin` 导入拉数；③ 不想碰 F12 则直接导 `.xlsx`/`.csv` 走 `smb connectors`。
     - **免填表打开看板并生成桌面快捷方式**：`smb serve` 启动且 `/readyz` 返回 200 后，直接运行 `uv run smb open-cockpit --port 8000` 自动初始化本机老板账号、在桌面自动生成带啄客 Logo 的本地联网看板快捷方式（macOS 为带啄客自定义图标的 `啄客AI看板.html`，Windows 为零 COM 的 `啄客AI看板.url` 绑定啄客 `.ico` 指向智能本地入口 `.html`；单独生成或改端口/局域网地址可运行 `uv run smb create-shortcut --port <端口>`）并在原生浏览器打开 `/cockpit`。安装收尾时向老板说明桌面快捷方式位置，方便日后直接双击访问。
     - **无滑块直连系统（拉卡拉/中科/助航）**：引导老板在本地终端交互无回显输入（`uv run smb fetch run <系统> --tenant default --days 30`），密码绝不进聊天框。
     - **未知新 ERP**：先读 [docs/erp-fetch-playbook.md](docs/erp-fetch-playbook.md) 与 [fetchers/zhoupu/API_SPEC.md](fetchers/zhoupu/API_SPEC.md)，严格引入 `readonly_guard.py` 并先 `--dry-run`。
- 接入 WorkBuddy / Cursor / Codex / Antigravity 只读查数 MCP 时，阅读 [docs/workbuddy-mcp-guide.md](docs/workbuddy-mcp-guide.md)。

## 四条工程底线

1. **版本通道与国内镜像加速**：检出最新稳定发布 Tag 时筛选 **`v1.*`**（`git tag -l "v1.*" --sort=-v:refname`），不要误切历史 `v2.1.*` 开发标签；国内慢时自动走 `https://xinjingxiao.com/zhuoke/` 核 SHA-256 下载。
2. **不在仓库建 `.env`、绝不落盘明文密码、绝不进聊天/命令行/历史**：系统配置统一由 `smb setup-security` 写入 `$SHANGMAO_HOME/runtime.env`（`0600`）；仅只读令牌原子 `0600` 落盘，明文密码绝不进对话、命令行、shell 历史或日志。
3. **只读不写生产 ERP & 数字 100% 确定性**：金额与毛利 100% 由 PostgreSQL 确定性核算，缺证标「待核」（`NULL ≠ 0`）；本地工作台 `/setup` 建号后请用**系统原生浏览器**打开 `/cockpit`。
4. **故障回传强制脱敏**：提交 Issue 前必须运行 `uv run python scripts/check_public_surface.py <脱敏目录>` 确认 `0 项需处理` 并经老板确认。
