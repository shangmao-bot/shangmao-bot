<!-- ZHUOKE_AI_PUBLIC_CLAUDE_ENTRYPOINT -->
# 啄客AI · Claude Code / WorkBuddy / AI 助手快速入口（CLAUDE.md）

本仓库为「啄客AI · 经销商生意洞察管家（新经销旗下AI产品 · v1.6.3）」开源发布版，已内置 **10 套 ERP 只读抓取器**（`fetchers/` + `smb fetch`，含 5 家一键就绪、3 家首次抓会话、2 家实验性）。

## 能力边界与防卡死熔断铁律（必先遵守）

- **终极目标**：在老板本机把真实授权的 ERP 经营数据安全、只读、准确地拉进本地 PostgreSQL，并在**电脑系统原生浏览器**中点亮可追原单的本地看板（装完代码或跑通 Demo 不算完成）。
- **六条防卡死铁律**：
  1. **绝不碰 Docker / `wsl.exe`**：默认走免 Docker 便携 PG16（`uv run smb db start`），适配禁用 `wsl.exe` 的 AI 沙箱；
  2. **绝不在 Windows 用 COM 对象置顶窗口**（禁 `New-Object -ComObject`）：文字请老板切窗或用原生 `Start-Process`；
  3. **绝不只在 AI 内置预览面板开 `/setup` 或 `/cockpit`**：AI 内置预览面板因 iframe 限制必白屏，必须先查 `/healthz` == 200 再用 `Start-Process` / `open` 在系统原生浏览器打开；
  4. **单次止损熔断（绝不连弹第 2/3/4 次窗）**：`--manual` 原生桌面窗内置 IE (`mshtml`) 秒熔断与 **20 秒白屏自动关窗**（`WEBVIEW_BLANK_SCREEN` / `WEBVIEW_MSHTML_FALLBACK`）。一旦报错或老板反馈白屏/滑块未过，立刻用 `Start-Process` / `open` 唤起电脑原生正常浏览器 + `--token-stdin`（支持 `Copy as cURL (cmd/bash)`、`Copy as PowerShell`、`Copy as fetch`、`copy(document.cookie)`、`authorization:`、裸 JWT、JSON 全部 7 种格式），再不行直接经老板同意走 `smb connectors` 免登录导表；
  5. **100% 零对话密码 & 严禁无痕或 AI 内置浏览器过滑块**：**绝不向老板索要明文密码到聊天框**；**严禁弹无痕浏览器（Incognito/InPrivate）、WorkBuddy 等 AI 内置浏览器或 Playwright 过滑块**；**严禁扫描或读取老板浏览器的本地 Cookie 库**；
  6. **升级/重启前先停旧 `smb serve` 后台进程**，并始终保持在同一工作目录执行，避免 `exit 127` 误报。

## 确定性三段主流程（零对话密码 · 按序自检推进）
1. **读协议并免 Docker 自动装机**：按 [啄客AI_项目说明与AI自动部署指南.md](啄客AI_项目说明与AI自动部署指南.md) 与 [AGENTS.md](AGENTS.md) 跑前置体检（`scripts/preflight.sh` / `scripts/preflight.ps1`）、`uv sync`、**不碰 Docker Desktop**，执行 `uv run smb setup-security --skip-db-alter` + `uv run smb db start` + `uv run smb setup-security` + `uv run smb db upgrade` + `uv run smb init`。
2. **询问 ERP 并按分级熔断自动拉数入库**：
   - 运行 `uv run smb fetch list` 确认 10 套内置抓取器成熟度分级（遇到未知 ERP 或需扩展板块先查 [docs/erp-fetch-playbook.md](docs/erp-fetch-playbook.md) 与 [fetchers/zhoupu/API_SPEC.md](fetchers/zhoupu/API_SPEC.md)，严格引入 `fetchers/_shared/readonly_guard.py` 并先跑 `--dry-run`）；
   - **带滑块系统（如舟谱）**：① 首选免 F12 非无痕原生桌面窗 `uv run smb fetch run zhoupu --tenant default --days 30 --manual`（已禁用无痕 `private_mode=False`，登完拖过滑块自动取 14 天牌拉数）；② 一旦遇到白屏/退化/风控，**立刻单次熔断切电脑原生正常浏览器**（`Start-Process` / `open` `"https://portal.zhoupudata.com/saas/tologin"`）请老板亲登并复制 `Copy as cURL` / `copy(document.cookie)` / `authorization` Value 之一，经 `Get-Clipboard` / `pbpaste | uv run smb fetch run zhoupu --tenant default --days 30 --token-stdin` 导入；③ 不想碰 F12 则直接走 `smb connectors` 导表入库；
   - **无滑块直连系统（拉卡拉/中科/助航）**：请老板在本地终端交互无回显输入（`uv run smb fetch run <系统> --tenant default --days 30`）；点亮看板后再按需 `--days 90` 补历史，并通过 `Start-Process` / `open` 打开本机原生浏览器 `http://127.0.0.1:<端口>/setup` / `/cockpit`。
3. **守住底线**：内置只读守卫绝不碰生产 ERP 写库；不在仓库写 `.env`、不把明文密码写进聊天/命令行/shell 历史/日志；严禁大模型自行算账（缺证标「待核」`NULL ≠ 0`）；故障反馈前必跑 `scripts/check_public_surface.py`。

## 四层增长思考范式与双层自优化飞轮（数据入库后的经营洞察规范）
数据拉进本地 PostgreSQL 后，做经营诊断与增长洞察须遵循 [docs/growth-mechanism-flywheel.md](docs/growth-mechanism-flywheel.md)：
- 按「先定性问题与对象 → 确定性 ERP 排噪 → 动态挑选 1～3 个适配技能 → 沿客×货×人×财×场×外六维交叉取证」分析，特别覆盖业务员换人与高应收诱发的主动降低销售供给排查；
- 优先复用内置只读诊断命令（`smb v2 growth-skills` / `smb v2 diagnose-growth` / `smb v2 meta-diagnose` / `smb v2 diagnose-mechanism`），严守可靠标识对齐、竞争解释与证伪条件；遇「保现金控风险 vs 放货抢增长」重大权衡时并列防守与进攻双路径交老板拍板；
- 通过双层可审计飞轮（内环：快照 → 三态反馈 → 时间切分回测 → 四门禁人审晋级；外环：高频未覆盖盲区自动起草脱敏锁审新工具孵化提案）持续进化，绝不跳过门禁自动修改线上规则。
