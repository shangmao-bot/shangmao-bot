# 啄客AI · 内置 11 套 ERP 只读抓取器套件（`fetchers/`）

本目录随「啄客AI」开源代码仓一并发布，包含 **11 个商贸行业常见 ERP / 财务 / B2B / SFA 系统的本机自助只读抓取器**，并按实测成熟度公开分级。

> **AI 助手与开发者必读手册（遇到新 ERP 或扩展缺失板块先看这两份！）**
> - 📘 **[《ERP 只读数据拉取、8 表标准契约与 AI 自主适配完全手册》](../docs/erp-fetch-playbook.md)**：汇总本目录 **11 套真实快消/财务系统的 6 大抓数范式**（直连 REST/RSA/SHA-1+MD5、强风控原生 WebView + 跨 iframe、传统 ASP.NET/XML、用友/畅捷通两段式会话重放、Excel 导出桥接、管家婆内网离线包）、**给低等级模型的 4 问快速分流决策树与 8 条保命红线**，以及 **8 张标准 CSV 字段字典与驾驶舱解锁映射**。
> - 📗 **[《舟谱云管家（Zhoupu ERP）只读接口路径、参数、字段与避坑手册》](zhoupu/API_SPEC.md)** · **[《好帮你 D 系列（奋德 ERP）只读接口与取数规范》](haobangni/API_SPEC.md)**：完整记录舟谱 11 接口与好帮你 18 只读接口（含可选账龄/逐单/盘盈盘亏）的路径、签名协议、字段映射与踩坑速查。

> **安全与合规边界（100% 零对话密码 · 诚实透明告知经销商老板）**
> 1. **严格只读（Read-Only Guard）**：所有抓取器内置只读请求守卫（`_shared/readonly_guard.py`），拒绝 `PUT/PATCH/DELETE` 与常见写操作路径关键词，仅拉取企业自身已授权账号下的销售明细、实时库存、门店与商品档案，绝不修改生产 ERP。
> 2. **零对话密码、零落盘、零命令行参数、零 shell 历史**：**绝不要求或接收在聊天框输入明文密码**；明文密码绝不写入仓库、配置、日志或 `--password` 命令行参数；落盘到 `$SHANGMAO_HOME/token_cache/` 的仅是原子 `0600` 权限的只读会话令牌。
> 3. **单次止损熔断链（硬纪律：严禁无痕或 AI 内置浏览器）**：① **首选零 F12（v1.6.4 `browser` 默认引擎）**：运行 `uv run smb fetch run zhoupu --tenant default --days 30 --manual` 拉起**独立非无痕系统原生 Edge/Chrome 窗口**（专用 `--user-data-dir`，绝不扫描日常 Cookie 库、绝不关闭日常浏览器），老板亲登+拖滑块后通过本机回环 CDP **当场自动提取 14 天令牌并拉数入库**；② **二级熔断（只触发一次，绝不连弹）**：若报 `BROWSER_CDP_UNAVAILABLE` 自动回退一次原生桌面 WebView（20 秒白屏/IE 内核自检熔断），仍受阻或老板反馈滑块未过，立刻用 `--open-system-browser`（或 `Start-Process` / `open`）唤起电脑原生默认正常浏览器并经 `Get-Clipboard` / `pbpaste | uv run smb fetch run zhoupu --tenant default --days 30 --token-stdin` 导入（7 种复制格式全支持，严禁扫描浏览器 Cookie 库）；③ 无滑块直连系统则在本地终端运行 `uv run smb fetch run <系统> --tenant default`（无回显交互输入，不进 `~/.zsh_history`），或走 `smb connectors` 免登录导表。
> 4. **不绕过验证码、严禁无痕**：遇滑块、图形或短信验证码时**绝不弹窗无痕模式或 AI 内置浏览器**，必须由经办人在电脑原生正常浏览器或非无痕原生窗口手动完成验证。

## 成熟度分级一览（6 家一键就绪 + 3 家首次抓会话 + 2 家实验性）

| 系统代号 | 中文名称 / 常用别名 | 成熟度 | 接入方式 | 所需输入 | 产出标准表 |
|---|---|---|---|---|---|
| `zhoupu` | 舟谱云管家 / 舟谱 ERP | **一键就绪** | 原生桌面窗 `--manual`（macOS WKWebView / Windows WebView2）亲登或 `--token-stdin` 导入 14 天 JWT + **11 只读接口分页拉取**（详见 [`zhoupu/API_SPEC.md`](zhoupu/API_SPEC.md)） | 手机号、密码（或 `--manual` / 已有 JWT+CID） | **8 张标准表**：`sales`、`inventory`（含效期/可售）、`stores`、`receivables`、`payments`、`purchases`、`fees`、`inventory_moves` |
| `haobangni` | 好帮你 D 系列 / 奋德 ERP | **一键就绪** | 纯标准库直连 SHA-1 登录 + MD5 防重放签名 + 自适应二分防截断与断点续拉（详见 [`haobangni/API_SPEC.md`](haobangni/API_SPEC.md)，亦支持单脚本独立交互运行） | 系统地址、账号、密码 | **9 张标准表**：`sales`、`inventory`（含可售/可选效期）、`stores`、`receivables`（含可选原生账龄/逾期）、`payables`（含可选到期节奏）、`payments`、`purchases`、`fees`、`inventory_moves` |
| `lakala` | 拉卡拉云掌柜 | **一键就绪** | 纯标准库直连认证换令牌 + 多接口分页拉取 | 账号、密码（可选系统地址） | `sales.csv`、`inventory.csv`、`stores.csv` |
| `zhongke-b2b` | 中科 B2B（zksr） | **一键就绪** | 纯标准库直连换 12 小时令牌 + 订单/售后/商品/门店/欠款全量拉取 | 账号、密码（可选系统地址） | `sales.csv`、`inventory.csv`、`stores.csv` |
| `zhuhang` | 助航 ERP | **一键就绪** | 纯标准库直连企业专属地址 XML 只读接口 | 系统地址、账号、密码 | `sales.csv`、`inventory.csv`、`stores.csv` |
| `guanjiapo-a8` | 管家婆 A8 | **一键就绪** | 接收内网 Windows 本地数据包（`.zip` 或目录），安全校验解压归一化 | 数据包路径（`--package-path`） | `sales.csv`、`inventory.csv`、`stores.csv` |
| `yifenxiao` | 益分销（经销商版） | **首次抓会话** | 本机 Playwright 内存填表捕获只读会话 + 自动分页拉取 | 账号、密码 | `sales.csv`、`inventory.csv`、`stores.csv` |
| `yonyou-tplus` | 用友 T+ / T+Cloud | **首次抓会话** | 本机 Playwright 捕获登录态与只读报表接口 + 纯标准库重放拉取 | 系统地址、账号、密码 | `sales.csv`、`inventory.csv`、`stores.csv` |
| `yongyou-haoyecai` | 用友好业财 / 畅捷通 | **首次抓会话** | 本机 Playwright 登录后点开销售/库存/客户菜单捕获只读接口再自动拉取 | 账号、密码 | `sales.csv`、`inventory.csv`、`stores.csv` |
| `qince` | 勤策 SFA | **实验性** | 需额外安装 `playwright/openpyxl/xlrd/requests`，当前仅桥接月度发货汇总（无库存/退货/成本）；生产稳定场景推荐 `smb connectors run qince-sfa` | 企业账号、用户名、密码 | 月度 `sales.csv`、`stores.csv`（库存标待核） |
| `laiken-fengchi` | 来肯蜂翅 | **实验性** | 纯标准库直登捕获会话令牌；需补录只读业务报表 `api_samples` 后才可导出三表 | 账号、密码 | 补录样本后导出三表 |

## 推荐安全命令（绝不把密码写进 shell history）

```sh
# 1) 查看全部 11 套抓取器的成熟度分级与本地令牌状态
uv run smb fetch list

# 2) 零对话密码模式（以舟谱为例：直接弹出本机浏览器窗口由老板亲自输密码+拖滑块）
uv run smb fetch run zhoupu --tenant default --days 90 --manual

# 3) 本地终端交互无回显输入（自动提示输入账号和密码，密码不回显、不进 ~/.zsh_history）
uv run smb fetch run zhoupu --tenant default --days 90

# 4) 如需脚本/管道调用（不落 shell history、不进 argv）
read -rs SMB_ERP_PASSWORD && export SMB_ERP_PASSWORD
SMB_ERP_ACCOUNT="<手机号或账号>" uv run smb fetch run lakala --tenant default --days 90
unset SMB_ERP_PASSWORD
```
