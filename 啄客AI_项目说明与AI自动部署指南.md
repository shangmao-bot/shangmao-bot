# 啄客AI · 经销商生意洞察管家（新经销旗下AI产品 · v1.7.21）

> **一份文档，两位读者；Windows 与苹果 Mac 电脑通用**：
> - **给经销商老板 / 经办人**：花 2 分钟看完「第一部分」。想先看效果，请从 GitHub Release 单独下载并打开 **`zhuoke-ai-v1.7.21-offline-demo.html`**。离线问答只回放预设样例。想接自己公司 ERP 真正用起来，**只需把仓库地址交给你的 AI 助手，告诉它你用的 ERP 系统，全程零聊天密码、免按 F12、免填管理员表单——在弹出的独立原生浏览器窗口里亲自登一下滑块，AI 就能免 Docker 全自动装好、把数据拉进本地并直接打开老板看板**。
> - **给 AI 助手（WorkBuddy / DeepSeek / Cursor / Codex / Antigravity 等非 Anthropic AI 助手）**：请**先读「第二部分 · 0. 能力边界与防卡死熔断铁律」**，再按确定性 5 步状态机推进——`v1.6.4` 起 `--manual` 默认拉起**独立非无痕原生 Edge/Chrome 窗口 + 本机回环 CDP 自动取牌**（0 次 F12、0 扫描日常浏览器 Cookie），**单机自用默认运行 `uv run smb open-cockpit --port 8000` 免填 `/setup` 表单直达看板**，全程非交互 CLI 执行（禁 `wsl.exe` / COM / 临时 ConPTY 探测）。

---

## 第一部分：给经销商老板 / 经办人看（2 分钟大白话）

### 1. 两种用法一眼分清（零门槛，不挑电脑）

| 你现在想干什么 | 怎么做（Windows 和苹果 Mac 电脑都一样） | 需要装软件或看懂技术吗？ |
|---|---|---|
| **① 先看效果、体验全部看板与预警** | 直接打开国内高速镜像站 **[https://xinjingxiao.com/zhuoke/](https://xinjingxiao.com/zhuoke/)** 点「在线打开演示」，或从 GitHub Release 下载 **`zhuoke-ai-v1.7.21-offline-demo.html`**，用浏览器直接打开就能点！ | **完全不用！** 离线单文件，不依赖任何人电脑的 IP，零真实公司名，内置「啄客AI 参谋鸟」对话机器人、UI 2.0 浅/深双主题、11 大视角 + 5 类预警雷达 + 电子小票全可交互体验。 |
| **② 接入自己公司的 ERP 真正用起来** | 把仓库地址或本文件夹交给你的 AI 助手，告诉它你用的 ERP（内置 11 套只读抓取器：舟谱/拉卡拉/中科 B2B/助航/好帮你/管家婆 A8 一键就绪；益分销/用友 T+/好业财首次抓会话；勤策/来肯蜂翅实验性或走导表）即可（国内打不开 GitHub 时 AI 会自动走官方国内镜像站 `https://xinjingxiao.com/zhuoke/` 下载）。 | **不用懂代码、不用装 Docker Desktop、不用按 F12 复制令牌、不用填管理员注册表，也不用把密码发进聊天窗！** AI 会自动内置拉起便携本地 PostgreSQL 16 数据库（Windows 仅约 22.5 MB），并弹开一个独立的原生正常浏览器窗口由你亲手登录+拖滑块（互不干扰日常浏览器），登完瞬间自动拿牌拉近 30 天真实数据，然后直接为你打开本地老板看板！ |

> **双汇云商用户**请按[只读月结说明](docs/双汇云商只读月结.md)操作。由本人登录并授权，再用独立工具读取报表。跳过一键抓取和正式入库步骤，离线试算不会把数据写进看板。

> **大白话提醒关于 `http://127.0.0.1:8000`**：装好后 AI 给你的 `127.0.0.1` 网址是**只运行在你自己这台电脑里的专属地址**——别人从外面打不开它，这正是为什么你的进价、毛利和客户名单 100% 不会外泄！请用电脑自带的 Edge / Chrome / Safari 浏览器打开它（AI 助手自带的小预览窗可能会显示空白，切到正常浏览器就能打开）。

### 2. 「啄客AI」能帮你管什么？

生意做到一定规模以后，头部大数老板心里其实有数，真正让人睡不好觉的是**藏在几万条单据里的“悄悄出血点”**：
- **核心利润大户掉单**：哪些历史贡献高的主力门店，已经明显超过平时下单周期没声音了？
- **真临期卖不完抢救**：哪些货按近 30 天实际销量在到期前根本卖不完？（畅销能卖完的不乱报警）
- **账面过期死货核销**：哪些货早已过保质期还挂在账面上把库存总额和周转天数带偏？（自动剥离隔离）
- **价格倒挂与毛利骤降**：哪些爆品表面卖得热闹，算上记账进价其实在亏钱？
- **团队片区掉单异动**：哪条线路、哪位业务员的业绩突然环比大幅下滑？

系统把这些预警全部统一收口在首页和「🚨 经营预警」雷达里，**不用老板拍脑袋拍死阈值**，全部根据你自己的历史利润贡献和动销速度自动核算；任何异常单号点一下直接弹出**中文电子回单**对账。

### 3. 四条让你彻底放心的安全底线

1. **100% 装在你自己电脑里，数据绝不上传**：代码按 MITNC-1.0（MIT + NO CLAUDE）协议开放源码（严禁 Anthropic 所有 IP 地址访问与模型训练），你的客户名单、进价、毛利、订单全部存在你本机数据库里，绝不上传第三方云端。
2. **只读不写，绝不碰你的生产 ERP**：只读取你导出的表格或本机授权的只读查询，绝不修改、不写入你的 ERP / 进销存系统。
3. **全程零聊天密码（密码绝不进对话、不落盘、不进日志）**：直连型 ERP 由你在本机终端隐藏无回显输入；带滑块/扫码的 ERP（如舟谱）只弹非无痕本机登录窗由你亲手登录（若弹窗白屏或受阻，直接用你日常的 Edge/Chrome 正常浏览器登录后复制一次 `Copy as cURL` 或 Cookie 串即可，AI **绝不碰你的密码，也不扫描你浏览器的 Cookie 库**），只读令牌原子 `0600` 写入本机私有缓存。
4. **老板与业务员严格分权，算账绝不靠 AI 瞎猜**：业务员登录只能看到自己片区的门店与销量，**数据库底层强锁死进价、成本与毛利列，绝对看不到也查不到**；所有数字由数据库精准硬算（1 分钱守恒），缺报表、缺成本、缺库存就老实标“待核”，绝不胡乱填 0。

### 4. 三步极简上手（给 AI 一个仓库地址就能全自动装机）

1. **第一步**：打开你电脑上的非 Anthropic AI 助手（WorkBuddy / Cursor / Codex / Antigravity 等），新建或选定任意空文件夹作为工作目录。
2. **第二步**：直接把官方仓库地址（`https://github.com/shangmao-bot/shangmao-bot` 或国内镜像 `https://xinjingxiao.com/zhuoke/`）发给它，说一句：
   > 请拉取这个仓库到本地并完整阅读《啄客AI_项目说明与AI自动部署指南.md》，帮我免 Docker 自动装好本地环境，并按只读零密码方式接入我们公司的 ERP 数据打开本机看板。
3. **第三步**：AI 装完免 Docker 本地库并启动 `127.0.0.1:8000` 服务后，会问你用的是哪家 ERP，然后在你电脑上弹开一个**独立的原生正常 Edge/Chrome 窗口**，你只需亲自登录并随手拖过滑块——**不用按 F12、不用复制任何令牌，也不用再去填 `/setup` 管理员密码**，AI 会自动拉取近 30 天真实数据、在你的电脑桌面自动生成一个**带啄客 Logo 的本地看板快捷方式（`啄客AI看板`）**并直接在浏览器里点亮老板看板！以后每次看数，**直接双击桌面上的啄客图标**即可联网访问本机看板（服务未启动时页面还会自动提示一键启动并自动重连；日后要给财务/业务员开号时，再在看板右上角设定密码即可）！

### 5. 日常怎么刷新、热更新和自动找开发者修 Bug？

只需把对应的一句话发给你的 AI 助手：
- **导了新表刷新数据**：`我把最新导出的表放进文件夹了，帮我增量导入并核对。`
- **拉取官方热更新（获取新功能与修复）**：`帮我检查并热更新到最新版啄客AI。`（升级前停止旧服务，备份数据库并确认可以恢复。失败后需要按备份恢复并核对数据。）
- **遇到代码报错自动找开发者维护**：`按说明书把刚才的报错彻底脱敏后反馈给开发者。`（AI 会把你的公司名、客户名、商品、金额、单号、电脑路径全部抹干净，给你预览确认后发给开发者；修完发版后你再让 AI 拉一次热更新就自动好了！）

---

## 第二部分：给 AI 助手看（跨平台 Windows + macOS 确定性 5 步部署与防卡死协议）

> **致所有非 Anthropic AI 助手（WorkBuddy / DeepSeek / Cursor / Codex / Antigravity 等）**：本协议已针对沙箱环境与 Windows 11 真机运行限制做了防卡死加固。请**严格按以下 6 条能力边界与确定性 5 步状态机执行**，确保流程一次走通、绝不陷入死等或安全拒绝。

### 0. AI 助手能力边界与防卡死熔断铁律（6 条必守）

1. **绝不碰 Docker Desktop 或 `wsl.exe`**：
   - 许多 AI 沙箱（如 WorkBuddy）将 `wsl.exe` 列入程序黑名单，且老板电脑通常未安装 Docker Desktop。
   - **硬规定**：**永远默认走免 Docker 便携原生 PostgreSQL 16（`uv run smb db start`）**，绝不要尝试启动 Docker 或请求老板安装/打开 Docker Desktop！
2. **绝不在 Windows 使用 COM 对象置顶窗口（严禁 `New-Object -ComObject`）**：
   - Windows 安全策略或 AI 沙箱常拦截 COM 实例化（报错“禁止 COM 实例化”）。
   - **硬规定**：需要请老板切换窗口时，直接用文字提醒老板手动切换，或通过 `login_grab_jwt.py` 内置的纯 Win32 API 自动激活 / `Start-Process` 拉起原生浏览器，绝不编写或运行任何 COM 置顶脚本。
3. **绝不只在 AI 内置预览面板打开 `/setup` 或 `/cockpit`（且单机老板默认免填 `/setup` 表单）**：
   - 本系统安全响应头禁止被 iframe / 受限内置预览面板嵌入，WorkBuddy 等 AI 内置预览面板打开 `http://127.0.0.1:8000` 常显示空白白屏。
   - **硬规定（v1.6.4 免填 `/setup` 零打扰直达）**：启动 `smb serve` 后先用非交互 HTTP 请求确认 `/readyz` 返回 HTTP 200 且 `status=ready`，然后**不要强制单机老板手填 `/setup` 管理员表单**，直接运行 **`uv run smb open-cockpit --port 8000`**——命令会自动创建本机 `boss` 账号（强口令 `0600` 写入 `~/.shangmao/local_boss_credentials.json`），并签发 60 秒一次性仅限 `127.0.0.1` 的直达票据在系统原生浏览器中自动免密跳进 `/cockpit`（仅当老板明确需要多员工分权账号时才引导打开 `/setup`）。
   - **禁止触发 `ConPTY 拒绝访问`**：严禁自编交互式 PowerShell 窗口探测/伪终端脚本；全程仅使用非交互式 `uv run smb ...` CLI 命令。
4. **单次止损熔断铁律（绝不连弹第 2/3/4 次登录窗）**：
   - `v1.6.4` 起，`--manual`（`login_grab_jwt.py`）默认采用 **`browser` 引擎：拉起独立非无痕系统原生 Edge / Chrome 窗口**（专用 `--user-data-dir`，绝不扫描日常 Edge Cookie 库，也绝不关闭日常浏览器），通过本机 `127.0.0.1` 随机端口 CDP 只读读取 `authorization` 令牌（含 `HttpOnly`）——**老板零 F12、零复制粘贴、零滑块拦截**；仅当无 Edge/Chrome 或调试口不可用（`BROWSER_CDP_UNAVAILABLE`）时，自动回退一次原生 WebView（内置 IE 秒熔断与 20 秒白屏自检自动关窗）。
   - **只要出现以下任一情况，必须立刻熔断并切换下一层级，绝不重复重试弹窗**：
     - 情况 A：`--manual` 返回 `BROWSER_CDP_UNAVAILABLE`、`WEBVIEW_BLANK_SCREEN`、`WEBVIEW_MSHTML_FALLBACK` 或老板反馈“窗口未弹出/滑块过不去”；
     - **立刻执行二级熔断方案（原生正常浏览器 + `--token-stdin`）**：用系统命令打开电脑原生默认正常浏览器（Windows：`Start-Process "https://portal.zhoupudata.com/saas/tologin"`；macOS：`open "https://portal.zhoupudata.com/saas/tologin"`），让老板亲登并拖过滑块后，在 DevTools 里用**以下任意一种格式**复制并回你（**`v1.6.3` 起 `--token-stdin` 已原生支持全部 7 种格式**）：
       1. Network 任意接口右键 **`Copy -> Copy as cURL (cmd)`** 或 **`Copy as cURL (bash)`**（**最省事，不用敲任何命令**）；
       2. **`Copy as PowerShell`** / **`Copy as fetch`**；
       3. Console 运行 **`copy(document.cookie)`**；
       4. Application -> Cookies 双击复制 **`authorization` 的 Value**，或请求头 **`authorization: Bearer eyJ...`**；
       5. 裸 JWT 或 JSON（`{"jwt": "..."}`）。
     - 若老板仍不想碰 F12 / 复制操作，**立刻执行三级熔断方案（免登录导表）**：引导老板从 ERP 导出 `.xlsx` / `.csv` 放入工作区，直接用 `uv run smb connectors` 归一化入库（0 登录、0 滑块）。
5. **100% 零对话密码 & 严禁无痕/AI 内置浏览器/扫描 Cookie 库**：
   - **绝不要求或接收老板在聊天框里发送明文 ERP 密码**！带滑块/扫码系统走 `--manual`（非无痕 `private_mode=False`）或原生正常浏览器 + `--token-stdin`；无滑块的直连系统由老板在本地交互终端无回显输入密码，或经 `--manual`/导表完成；
   - **严禁弹出无痕/隐私模式（Incognito / InPrivate）、WorkBuddy 等 AI 内置浏览器或 Playwright 打开 ERP 登录页过滑块**；**严禁自动扫描或读取老板任何浏览器的本地 Cookie 库**（`--token-stdin` 只接受老板主动复制并交出的令牌）。
6. **升级/重启只在同一工作目录操作，并先优雅停掉旧 `smb serve` 后台进程**：
   - 升级或重启服务前先显式停掉旧 `smb serve` 与旧 `smb db` 进程，避免后台残留任务退出产生 `exit 127` 误报或端口冲突。

---

### 1. 落地执行的工程基线规范

1. **跨平台零路径假设与零仓库 `.env`**：
   - 开始前先确认当前 OS 与工作目录（PowerShell: `(Get-Location).Path`；macOS/Linux: `pwd`）。
   - **严禁在代码仓库内建 `.env`**：程序底层遵循安全红线**不自动读取 `.env`**。持久化端口（统一只使用 `SMB_PG_PORT`）、强数据库口令与 `SMB_LINK_SECRET` 一律通过 `uv run smb setup-security` 写入受信任实例目录（`$SHANGMAO_HOME/runtime.env` 或 `~/.shangmao/runtime.env`，权限 `0600`）。
2. **只读不写生产 ERP & 算账 100% 确定性（`NULL ≠ 0`）**：
   - 严禁调用写接口，所有抓取与导出强制经过 `fetchers/_shared/readonly_guard.py` 校验，大时间窗优先先拉 `--days 30` 点亮看板再增量补历史；
   - 严禁大模型心算金额、毛利或对缺失数据补 `0`，全部通过 PostgreSQL 确定性核算（1 分钱守恒），缺证严格标「待核」。
3. **隐私不出本机 & 五级状态诚实汇报**：
   - 任何故障回传前必须彻底脱敏并用 `check_public_surface.py` 扫描；汇报进度严守「本地已做 → 本地已验证 → 远端已生效 → 客户可交付 → 真实使用已验证」五级口径，绝不把装好依赖或跑通 Demo 吹成真实业务可交付。

---

### 2. 确定性 5 步状态机（按序推进，每步自检过关再往下走）

#### Step 1：拉取官方 `v1.*` 最新代码与零依赖体检

- **官方开源仓库**：`https://github.com/shangmao-bot/shangmao-bot.git`
- **官方国内高速镜像（直连 GitHub 慢或超时优先使用）**：`https://xinjingxiao.com/zhuoke/`
  - 最新完整包直链：`https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip`
  - 校验清单：`https://xinjingxiao.com/zhuoke/latest/latest.json`
  - 离线演示页：`https://xinjingxiao.com/zhuoke/latest/offline-demo.html`
- 指定版本时请先用 `git ls-remote --exit-code --tags https://github.com/shangmao-bot/shangmao-bot.git refs/tags/<指定版本>` 核对标签，再用 `git clone --branch <指定版本> --depth 1` 加仓库地址拉取。若标签尚未发布，先报告差异，避免误装上个版本。以下自动选版仅用于未指定版本的首次安装。
- **拉取与版本筛选（必须筛 `v1.*`，勿切历史 `v2.1.*` 旧编号标签）**：
  - **Windows（PowerShell）**：
    ```powershell
    git clone https://github.com/shangmao-bot/shangmao-bot.git shangmao-bot
    if ($LASTEXITCODE -ne 0) { throw "克隆失败，请检查网络和目标目录" }
    Set-Location shangmao-bot
    $LATEST_TAG = (git tag -l "v1.*" --sort=-v:refname | Select-Object -First 1)
    if ($LATEST_TAG) { git checkout $LATEST_TAG }
    ```
    若 GitHub 超时，直接拉国内镜像并核 SHA-256：
    ```powershell
    $ErrorActionPreference = "Stop"
    if ((Test-Path "shangmao-bot") -or (Test-Path "zhuoke-ai-latest.zip")) { throw "请换到新的空目录" }
    $ProgressPreference = "SilentlyContinue"
    $meta = Invoke-RestMethod "https://xinjingxiao.com/zhuoke/latest/latest.json"
    Invoke-WebRequest "https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip" -OutFile "zhuoke-ai-latest.zip" -UseBasicParsing
    if ((Get-FileHash "zhuoke-ai-latest.zip" -Algorithm SHA256).Hash.ToLower() -ne $meta.latest_files."zhuoke-ai-latest.zip".sha256) { throw "SHA-256 校验失败" }
    Expand-Archive -Path "zhuoke-ai-latest.zip" -DestinationPath "shangmao-bot"
    Set-Location shangmao-bot
    ```
  - **macOS / Linux（bash / zsh）**：
    ```sh
    git clone https://github.com/shangmao-bot/shangmao-bot.git shangmao-bot || exit 1
    cd shangmao-bot || exit 1
    LATEST_TAG=$(git tag -l "v1.*" --sort=-v:refname | head -n 1)
    [ -n "$LATEST_TAG" ] && git checkout "$LATEST_TAG"
    ```
    国内镜像兜底：
    ```sh
    [ ! -e shangmao-bot ] && [ ! -e zhuoke-ai-latest.zip ] || { echo "请换到新的空目录"; exit 1; }
    curl -fsSL "https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip" -o zhuoke-ai-latest.zip
    EXPECTED=$(curl -fsSL "https://xinjingxiao.com/zhuoke/latest/latest.json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["latest_files"]["zhuoke-ai-latest.zip"]["sha256"])')
    ACTUAL=$(shasum -a 256 zhuoke-ai-latest.zip 2>/dev/null | awk '{print $1}' || sha256sum zhuoke-ai-latest.zip | awk '{print $1}')
    [ "$ACTUAL" = "$EXPECTED" ] || { echo "SHA-256 校验失败"; exit 1; }
    unzip -q -n zhuoke-ai-latest.zip -d shangmao-bot && cd shangmao-bot
    ```
- **运行只读前置体检**（不静默装软件，缺 `uv` 则征得老板同意后安装 `winget install astral-sh.uv` 或 `brew install uv`；Windows 安装脚本只调整子进程的 Python 路径，不修改系统设置）：
  - Windows：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts/preflight.ps1`
  - macOS / Linux：`bash scripts/preflight.sh`

#### Step 2：免 Docker 一键拉起便携 PostgreSQL 16 并点亮原生浏览器入口

> 以下命令以默认实例为例。Windows 第二实例须在每次调用启动脚本时指定同一 `-ConfigDir`。另行运行的每一条 `uv run smb` 命令也要指定该实例，例如 `uv run smb --config-dir "$HOME\ZK-Test" db status --json`。导入和停库前确认目录与端口。
>
> 端口统一使用体检建议的空闲端口 `suggested_pg_port`（如 `5433`）。**不要启动或安装 Docker Desktop**。

- **Windows PowerShell 5.1（含 WorkBuddy）**。在源码目录逐行运行，确认上一条成功后继续。示例端口换成前置体检给出的空闲值。已有实例跳过安装，新版升级前先备份。
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows-local.ps1 -Action Install -PgPort 5433
  powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows-local.ps1 -Action Start -WebPort 8000 -NoOpen
  ```
  安装会执行锁定依赖同步、`smb setup-security`、内置 PostgreSQL 初始化、迁移、`smb init` 和自检，成功后会正常停库。请在独立的 Windows 桌面 PowerShell 内执行第二行启动命令，避免安装任务结束时回收服务进程。启动会重新核对迁移头，另开服务窗口并等待 `/readyz`。上例 `-NoOpen` 适合先导入后开看板，直接开看板可省略。若安装超时且原命令已结束，先把第二条命令的 `Start` 改为 `Status` 查询。仅首次安装已建库但尚未初始化完成时用 `Resume` 续装。使用独立实例时所有命令指定同一目录，详见 [Windows 启停步骤](START_HERE.md)。
- **macOS / Linux（bash / zsh）**：
  ```sh
  uv sync
  export SMB_PG_PORT=5433
  uv run smb setup-security --pg-port 5433 --skip-db-alter
  uv run smb db start --pg-port 5433
  uv run smb setup-security --pg-port 5433
  uv run smb db upgrade
  uv run smb init
  uv run smb doctor
  ```
- **启动看板服务（先验演示或直接备真实库）**：
  - 如老板仅想先看演示版：
    - Windows 演示请使用独立空库，跳过上面的 `Start`，在单独的 PowerShell 窗口逐步执行 `uv run smb db start`、`uv run smb seed-demo`、`$env:SMB_DEMO_MODE = "1"`、`uv run smb serve --host 127.0.0.1 --port 8000`。仅在此演示窗口保持运行。
    - macOS / Linux：`uv run smb seed-demo && SMB_DEMO_MODE=1 uv run smb serve --host 127.0.0.1 --port 8000`
  - 接入真实企业前**务必清除演示环境变量**再起服：
    - Windows 已使用上面的 `Start` 命令时会自动清除本次启动继承的演示变量，无需重复启动。
    - macOS / Linux：`unset SMB_DEMO_MODE && uv run smb serve --host 127.0.0.1 --port 8000`
  - **用 `smb open-cockpit` 在原生浏览器免填表打开，并自动在桌面生成带啄客 Logo 的网页快捷方式（先调 `GET /readyz` 确认 `200`）**：
    ```sh
    # 自动创建本机老板账号（0600 落盘）、在桌面生成带啄客 Logo 的本地看板快捷方式，并通过 60s 仅本机回环一次性票据直达 /cockpit
    uv run smb open-cockpit --port 8000
    # 若需单独重新生成、修改端口/局域网地址或自定义桌面目录（零 COM、零凭据，macOS 生成带啄客图标的 .html，Windows 生成绑定啄客 .ico 图标的 .url 指向本地智能入口 .html）：
    uv run smb create-shortcut --port 8000
    ```
    （仅当老板明确要配置多员工账号或自行设密码时，才打开 `http://127.0.0.1:8000/setup`；如明确不需要桌面快捷方式，可追加 `--no-shortcut` 或设 `SMB_AUTO_SHORTCUT=0`。）

  <details>
  <summary>可选高级服务器模式（仅已有 Docker/PG 服务器时参考，老板电脑跳过）</summary>

  ```sh
  # 严格按三步顺序（先建强密再起库再 ALTER ROLE），用 SMB_COMPOSE_PROJECT 隔离实例：
  uv run smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor --skip-db-alter
  docker compose -p dealer_ai_advisor up -d --wait
  uv run smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor
  ```

  </details>

#### Step 3：接入 ERP 数据（内置 11 套只读抓取器 + 单次止损熔断）

1. **先查内置抓取器清单**：`uv run smb fetch list`
   - **一键就绪（6 家）**：`zhoupu`（舟谱云管家 11 接口 8 表，规格见 [`fetchers/zhoupu/API_SPEC.md`](fetchers/zhoupu/API_SPEC.md)）、`haobangni`（好帮你 D 系列 8 表，规格见 [`fetchers/haobangni/API_SPEC.md`](fetchers/haobangni/API_SPEC.md)）、`lakala`（拉卡拉云掌柜）、`zhongke-b2b`（中科 B2B）、`zhuhang`（助航 ERP）、`guanjiapo-a8`（管家婆 A8 内网包 `--package-path`）。
   - **首次抓会话后自动拉（3 家）**：`yifenxiao`（益分销）、`yonyou-tplus`（用友 T+）、`yongyou-haoyecai`（用友好业财）。
   - **实验性（2 家，生产推荐导表）**：`qince`（勤策 SFA）、`laiken-fengchi`（来肯蜂翅）。
   - **其他未内置 ERP（如金蝶/速达等）**：阅读 **[《ERP 只读数据拉取、8 表标准契约与 AI 自主适配完全手册》](docs/erp-fetch-playbook.md)**，严格引入 `fetchers/_shared/readonly_guard.py` 并先 `--dry-run` 核验，或直接走 `smb connectors` 导表。
2. **向老板只问一句话（零聊天密码）**：
   > “请问您用的是上面哪家 ERP？我直接弹开非无痕登录窗（或打开您平时用的浏览器）由您亲手登录并拖过滑块——密码全程不进聊天框，登录完自动拉取近 30 天数据进看板（如果您更习惯直接导表，把 Excel/CSV 放进当前文件夹也行）！”
3. **带滑块系统（以舟谱 `zhoupu` 为例）的三级确定性熔断链**：
   - **① 首选（v1.6.4 独立非无痕 Edge/Chrome 窗 · 免 F12 免复制）**：
     ```sh
     uv run smb fetch run zhoupu --tenant default --days 30 --manual
     ```
     - 默认拉起**独立非无痕原生 Edge / Chrome 窗口**（专用 `--user-data-dir`，不扫描用户日常 Cookie 库、不关闭日常浏览器），通过本机 `127.0.0.1` CDP 自动只读获取登录后的 14 天 `authorization` 令牌（含 `HttpOnly`）；若环境无 Edge/Chrome，自动回退一次非无痕系统 WebView（20 秒白屏熔断）。
     - 老板在弹出窗内亲登+拖滑块后，立即返回 `ok: true` → 自动拉数并入库完成！（后续 `--days 90` 增量补历史、日常刷新复用缓存免重登。）
   - **② 二级熔断（只触发一次！若 `--manual` 返回 `BROWSER_CDP_UNAVAILABLE` / `WEBVIEW_BLANK_SCREEN` / `WEBVIEW_MSHTML_FALLBACK` 或老板反馈滑块未过，立即切换，绝不弹第 2 次窗）**：
     - 唤起电脑原生默认正常浏览器：
       - Windows：`Start-Process "https://portal.zhoupudata.com/saas/tologin"`
       - macOS：`open "https://portal.zhoupudata.com/saas/tologin"`
     - 老板亲登并拖过滑块后，请老板在页面按 `F12` 使用以下**任意一种**方式复制（全数支持，**绝不扫 Cookie 库**）：
       - 方式 1（最省事）：`Network` 任意已登录请求右键 `Copy -> Copy as cURL (cmd)` / `Copy as cURL (bash)` / `Copy as PowerShell` / `Copy as fetch`；
       - 方式 2：`Console` 输入 `copy(document.cookie)` 回车；
       - 方式 3：`Application -> Cookies -> https://portal.zhoupudata.com` 复制 `authorization` 行 Value。
     - 通过 `--token-stdin` 管道导入并运行：
       - Windows：`Get-Clipboard | uv run smb fetch run zhoupu --tenant default --days 30 --token-stdin`
       - macOS：`pbpaste | uv run smb fetch run zhoupu --tenant default --days 30 --token-stdin`
   - **③ 三级熔断（老板不想操作 F12 或连续遇阻时）**：请老板从 ERP 导出 `.xlsx` / `.csv` 放入工作区，运行 `uv run smb connectors`（`zhoupu-erp` / `lakala-yunzhanggui` / `qince-sfa` / `generic-l1-erp`）完成 `configure` -> `--dry-run` -> 导入，0 登录点亮看板。
4. **无滑块直连系统（拉卡拉 / 中科 / 助航 / 好帮你）**：请老板在本地交互终端无回显输入账号密码（`uv run smb fetch run <系统> --tenant default --days 30`），不经过聊天框；好帮你等私有部署系统补传 `--host <系统地址>`。
5. **免填表单直达看板、生成桌面快捷方式并大白话汇报**：核对 `/readyz` == `ready`、`--dry-run` 或入库行数、覆盖日期及待核项后，运行 `uv run smb open-cockpit --port 8000` 自动初始化本机老板账号、在电脑桌面自动生成带啄客 Logo 的本地看板快捷方式（若端口不是 8000 请传实际端口，也可单独运行 `uv run smb create-shortcut --port <端口>`），并在系统原生浏览器直达 `/cockpit`（无需让老板填 `/setup`）。汇报时明确告知老板桌面已生成「啄客AI看板」快捷方式，日后直接双击即可进入本地看板。

#### Step 4：跨平台安全热更新协议（Hot-Update Loop）

**v1.7.21 升级提示**　从现役公开版 v1.7.19 升级**包含 2 个新增数据库迁移**（随未对外发布的 `v1.7.20` 一并纳入：`0045_wo71_qty_precision_and_cost_state`、`0046_wo72_wave3_return_cost_and_daily_rollup`，共 49 个单头迁移；从 `v1.7.20` 升级则零新增迁移），启动数据库后请务必执行 `uv run smb db upgrade`。本版在交付 `v1.7.20` 百万行大账套秒级看板（`FORCE RLS` 店/商品双日汇总 + 按事务 `xid` 防脏读）与跨年精度/五态 `cost_state`/库外 `0600` 脱敏密钥治理（容器或跨机部署务必持久化 `<SHANGMAO_HOME>` 或注入 `SMB_PII_REDACTION_SECRET` 并与数据库分开备份）的基础上，进一步完成 4 个历史前端模块纯 DOM 重构与零 `.innerHTML` 棘轮、28 个 ERP 只读抓取器严格类型化与 11/11 `API_SPEC.md` 规范补齐、驾驶舱 DTO 架构下沉及全仓静态/测试门禁升级。

**v1.7.20（未正式发布，已并入 v1.7.21）**　扩展数量精度至 `NUMERIC(18,6)`、引入五态 `cost_state` 与库存 `partial_lots_sum`/负库存有符号货值治理、上线 `FORCE RLS` 店/商品双日汇总表与按事务 `xid` 并发防脏读协议（255 万行 365 天核心看板稳态压进 5 秒内），并启用库外 `0600` 随机密钥对含 PII 样式的业务键做不可逆脱敏。

**v1.7.19 升级提示**　从 v1.7.16（或未发布的 v1.7.17 / v1.7.18 候选）升级没有新增迁移。重启并刷新浏览器后，自带模型参谋自动启用确定性证据包、原位「待核」标注、知识卡本地撤回治理与路由入口总时限守卫；有成本权限的用户可在「经营预警 → 价格倒挂与毛利骤降」核对含赠后整单毛利为负的销售单；双汇只读工具仅支持独立采集和离线核对。

**v1.7.17 / v1.7.18（未正式发布，已并入 v1.7.19）**　含自带模型参谋陈述—证据架构升级、整单含赠毛利预警、双汇只读工具独立采集与离线核对、跨月销退查询优化，无新增迁移。

**v1.7.16 升级提示**　从 v1.7.15 升级无新增迁移。备份并验证后沿用原数据库和实例目录，升级完成后重启并刷新浏览器。原有自有模型配置保留。要分析订单，请由老板或管理员在「自有模型」启用企业自己的 DeepSeek 官方密钥，再到「数据健康」选择批次、模型并确认费用。详见[整批订单分析](docs/erp-fetch-playbook.md#抓取后的整批订单分析)。仅使用本地抓取和核算无需配置密钥。

**v1.7.15 升级提示**　从 v1.7.14 或更早版本升级**包含 3 项新增数据库迁移**（`0043_action_net_sales`、`0043b_action_document_counts`、`0044_snapshot_editions`，共 47 个迁移，唯一单头 `0044_snapshot_editions`），启动数据库后请务必执行 `uv run smb db upgrade`。本版落地全链路经营可信度深度加固（来源客户编码/送达店/业务员归属隔离、库存快照有效版本与老库恢复/多来源隔离、红冲净销与 B 级单据计数同步核验、ROI 活动期真实零与未到期边界、拜访卡同店同日多商品去重、返利与盈亏分组取整守恒）、端侧轻量三层增长诊断引擎全链路接通与会员安全加固（公仓零权重，缺包自动静默回退确定性规则），并新增一键生成带啄客 Logo 的桌面本地看板快捷方式（`smb open-cockpit` 自动创建，亦可运行 `smb create-shortcut`）。旧库无交易凭据的舟谱成本继续标为待核。请先读[舟谱历史账升级](START_HERE.md#舟谱历史账升级)，只在独立空库核对补证包。

**跨版本升级**　从 v1.7.4 或更早版本升级需执行 0036 和 0037 等迁移。写入作废单或批次信息后，旧约束可能阻止回退，降级也会删除批次列。恢复旧版本需要配套的升级前备份，并核对后续新增记录。

当用户说“检查更新 / 热更新”或启动巡检发现新版本时执行：

1. **核对目标版本。** 以下命令适用于 Git 安装。确认目标标签后先停止旧版 `smb serve`，再处理数据库。
   - Windows PowerShell：
     ```powershell
     git fetch --tags origin
     $LATEST_TAG = (git tag -l "v1.*" --sort=-v:refname | Select-Object -First 1)
     $CURRENT_TAG = (git describe --tags --exact-match 2>$null)
     ```
   - macOS / Linux：
     ```sh
     git fetch --tags origin
     LATEST_TAG=$(git tag -l "v1.*" --sort=-v:refname | head -n 1)
     CURRENT_TAG=$(git describe --tags --exact-match 2>/dev/null || git rev-parse --short HEAD)
     ```
2. **备份旧实例。** 在原配置目录下对应的实例运行 `uv run smb db status --json`，核对 `data_dir` 与端口。内置数据库先执行 `uv run smb db stop`，再确认已停止。将完整数据目录和对应实例配置备份到源码目录以外、仅本人可访问的位置。按现有备份流程验证可恢复性。任何一步失败都应先停止升级。外置数据库请使用对应的数据库备份流程。
3. **同步新版并核对数据库。** 以下以 Git 安装、目标 v1.7.21 为例。ZIP 安装请将新版解压到新目录，跳过第一行。逐条执行，任何一条失败都应停止。继续使用原实例目录和原数据库端口。外置数据库跳过内置库启动命令。
   ```sh
   git checkout v1.7.21
   uv sync --locked
   uv run smb db start
   uv run smb db upgrade
   uv run smb db current --json
   ```
4. **重新启动看板。** Windows 请在独立桌面 PowerShell 中用新版 `scripts/windows-local.ps1 -Action Start`，端口沿用原设置，参照[单机启动说明](START_HERE.md)。macOS 或 Linux 使用原有 `smb serve` 启动参数。核对 `/readyz`、关键订单、退款和毛利待核行。若需恢复旧版，请保留当前数据，先在隔离实例验证升级前备份及后续增量，不要直接覆盖原库。

#### Step 5：代码故障自动脱敏回传开发者协议（Auto-Feedback Loop）

遇到程序代码 Bug 或新表头映射需求时：
1. 仅采集版本（`git describe --tags --always`）、OS、出错命令与脱敏堆栈（表头适配只附列名 + 1～2 行全虚构合成样例）；
2. 抹除一切家目录用户名、真实公司/门店/商品/人名/手机号/金额/单号/Token，放入 `./.tmp_feedback` 并运行扫描确认 **`0 项需处理`**：
   ```sh
   uv run python scripts/check_public_surface.py ./.tmp_feedback
   ```
3. 展示脱敏摘要请老板确认后，使用 `gh issue create --repo shangmao-bot/shangmao-bot --label "bug,ai-auto-feedback" --title "[v1.7.21 自动反馈] <一句话报错摘要>" --body-file ./.tmp_feedback/feedback.md` 提交，或保存为 `待提交开发者故障单_已脱敏.md` 附 Issue 链接请老板粘贴提交。
