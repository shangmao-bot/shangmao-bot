# 啄客AI · 经销商生意洞察管家（新经销旗下AI产品 · v1.2.0 开源正式版）

> **一份文档，两位读者；Windows 与苹果 Mac 电脑通用**：
> - **给经销商老板 / 经办人**：花 2 分钟看完「第一部分」。想先看效果，直接双击 GitHub Release 下载包里的 **`打开看演示_啄客AI_v1.2.0.html`**（或 `zhuoke-ai-v1.2.0-offline-demo.html`，不联网、不装软件、不需要任何 IP 地址；若仅克隆了源码仓库，可让 AI 跑一行命令现场生成）；想接自己公司 ERP 真正用起来，把仓库地址或文件夹交给你的 AI 助手即可按协议装好。
> - **给 AI 助手（WorkBuddy / Cursor / Claude Code / Codex / Antigravity 等）**：直接按「第二部分：跨平台 AI 自动执行协议」逐步落地——先跑零依赖前置体检脚本，再拉取 `v1.*` 稳定代码、执行 `smb setup-security` 安全建库、引导用户在本机 `127.0.0.1` 自输账号密码、导入导表、接入 WorkBuddy MCP 与群早晚报，并在代码报错时自动脱敏回传开发者维护。

---

## 第一部分：给经销商老板 / 经办人看（2 分钟大白话）

### 1. 两种用法一眼分清（零门槛，不挑电脑）

| 你现在想干什么 | 怎么做（Windows 和苹果 Mac 电脑都一样） | 需要装软件或看懂技术吗？ |
|---|---|---|
| **① 先看效果、体验全部看板与预警** | 直接打开国内高速镜像站 **[https://xinjingxiao.com/zhuoke/](https://xinjingxiao.com/zhuoke/)** 点「在线打开演示」，或双击下载包里的 **`打开看演示_啄客AI_v1.2.0.html`**，用浏览器直接打开就能点！ | **完全不用！** 离线单文件，不依赖任何人电脑的 IP，零真实公司名，内置「啄客AI 参谋鸟」对话机器人、UI 2.0 浅/深双主题、10 大视角 + 5 类预警雷达 + 电子小票全可交互体验。 |
| **② 接入自己公司的 ERP 真正用起来** | 把本文件夹放到你电脑任意位置（Windows 比如 `D:\我的AI参谋` 或桌面都行，**不用管路径**），连同你的 ERP 导表放一起，交给你的 AI 助手读本说明书即可（国内打不开 GitHub 时 AI 会自动走官方国内镜像站 `https://xinjingxiao.com/zhuoke/` 下载）。 | **不用懂代码！** AI 会自动适配你的 Windows / Mac 电脑，从官方开源仓库或国内镜像站拉取代码并在你本机搭好，你只需要在弹出的本地网页里**自己输入账号密码**。 |

> **大白话提醒关于 `http://127.0.0.1:8000`**：装好后 AI 给你的 `127.0.0.1` 网址是**只运行在你自己这台电脑里的专属地址**——别人从外面打不开它，这正是为什么你的进价、毛利和客户名单 100% 不会外泄！如果想让同公司同事或手机扫码看，让 AI 帮你开局域网或手机扫码模式即可。

### 2. 「啄客AI」能帮你管什么？

生意做到一定规模以后，头部大数老板心里其实有数，真正让人睡不好觉的是**藏在几万条单据里的“悄悄出血点”**：
- **核心利润大户掉单**：哪些历史贡献高的主力门店，已经明显超过平时下单周期没声音了？
- **真临期卖不完抢救**：哪些货按近 30 天实际销量在到期前根本卖不完？（畅销能卖完的不乱报警）
- **账面过期死货核销**：哪些货早已过保质期还挂在账面上把库存总额和周转天数带偏？（自动剥离隔离）
- **价格倒挂与毛利骤降**：哪些爆品表面卖得热闹，算上记账进价其实在亏钱？
- **团队片区掉单异动**：哪条线路、哪位业务员的业绩突然环比大幅下滑？

系统把这些预警全部统一收口在首页和「🚨 经营预警」雷达里，**不用老板拍脑袋拍死阈值**，全部根据你自己的历史利润贡献和动销速度自动核算；任何异常单号点一下直接弹出**中文电子回单**对账。

### 3. 四条让你彻底放心的安全底线

1. **100% 装在你自己电脑里，数据绝不上传**：代码按 AGPL-3.0 协议免费开源，你的客户名单、进价、毛利、订单全部存在你本机数据库里，绝不上传第三方云端。
2. **只读不写，绝不碰你的生产 ERP**：只读取你导出的表格或本机授权的只读查询，绝不修改、不写入你的 ERP / 进销存系统。
3. **账号密码只由你自己在本机输入**：不管是「啄客AI」的管理员密码，还是你 ERP 的登录密码，**千万不要发到 AI 聊天窗口里**——系统启动后会打开你电脑自己的浏览器网页，由你亲自输入、亲自保管。
4. **老板与业务员严格分权，算账绝不靠 AI 瞎猜**：业务员登录只能看到自己片区的门店与销量，**数据库底层强锁死进价、成本与毛利列，绝对看不到也查不到**；所有数字由数据库精准硬算，缺报表就老实标“待核”，绝不胡乱填 0。

### 4. 三步极简上手（放进电脑任意文件夹就能跑）

1. **第一步**：把本文件夹放到你电脑任意位置（Windows 或 Mac 均可，路径里有没有中文都没关系）；如果你手头已有 ERP 导出的销售/库存/客户表（舟谱、拉卡拉、勤策或任意进销存导出的 Excel/CSV），也直接放进这个文件夹。
2. **第二步**：打开你电脑上的 AI 助手（WorkBuddy / Cursor / Claude Code / Codex / Antigravity 等），把这个文件夹设为工作目录，复制下面这句话发给它：
   > 请完整阅读当前文件夹里的《啄客AI_项目说明与AI自动部署指南.md》，自动识别我的电脑系统（Windows 或 Mac）和当前文件夹路径，按里面的「AI 自动执行协议」帮我拉取最新代码、搭好本地环境并启动看板。
3. **第三步**：AI 会自动从官方仓库拉取代码、建好本地数据库并给出你电脑的本地网址（如 `http://127.0.0.1:8000/setup`）；你在浏览器打开后**自己设置老板账号和密码**，如需导 ERP 报表按提示在你自己电脑导出即可，几分钟就能看到全套经营看板！

### 5. 日常怎么刷新、热更新和自动找开发者修 Bug？

只需把对应的一句话发给你的 AI 助手：
- **导了新表刷新数据**：`我把最新导出的表放进文件夹了，帮我增量导入并核对。`
- **拉取官方热更新（获取新功能与修复）**：`帮我检查并热更新到最新版啄客AI。`（升级前 AI 会先自动备份你的本地数据库，失败自动恢复，零数据丢失风险。）
- **遇到代码报错自动找开发者维护**：`按说明书把刚才的报错彻底脱敏后反馈给开发者。`（AI 会把你的公司名、客户名、商品、金额、单号、电脑路径全部抹干净，给你预览确认后发给开发者；修完发版后你再让 AI 拉一次热更新就自动好了！）

---

## 第二部分：给 AI 助手看（跨平台 Windows + macOS 自动执行与维护协议）

> **致执行本说明书的 AI 代理**：请将下文视作标准作业程序（SOP）。你必须**先检测当前操作系统与当前工作目录**，绝不假定用户是 macOS，也绝不写死任何路径或外机 IP。每完成一个阶段，用简洁大白话向用户汇报进度和需要用户亲自在浏览器完成的步骤。

### 0. AI 不可逾越的 6 条工程红线

1. **跨平台零路径假设与零仓库 `.env`（`CROSS_PLATFORM_CWD`）**：
   - 开始前必须先探测当前 OS（Windows vs macOS/Linux）和**当前工作目录**（Windows PowerShell: `(Get-Location).Path`；macOS/Linux: `pwd`）。
   - **严禁在代码仓库内建 `.env`**：程序底层遵循安全红线**不自动读取 `.env`**（防止凭据误提交至 Git）。持久化端口、强数据库口令与 `SMB_LINK_SECRET` 一律通过 `uv run smb setup-security` 写入受信任实例目录（`$SHANGMAO_HOME/runtime.env` 或 `~/.shangmao/runtime.env`，权限 `0600`），启动时由 CLI 自动按白名单加载（且进程环境变量优先于 `runtime.env`）。
   - 所有导表扫描与导出备份一律基于**当前工作目录相对路径**，严禁写死他人机器的绝对路径或把 `127.0.0.1` 当成可发给外人的公网地址。
2. **凭据人机分离（`SECRET_ZERO_LEAK`）**：
   - 严禁向用户索要明文密码（ERP 密码、系统管理员密码、数据库密码），严禁在对话、日志或 Issue 中出现密码或密钥。
   - 首次初始化建号必须由用户在**部署本机浏览器**打开 `http://127.0.0.1:<端口>/setup` 亲手输入（服务端底层强锁仅允许本机回环连接，彻底防局域网抢注）；ERP 导出或路线 E 登录必须由用户在本机浏览器/终端亲自完成（含滑块与短信验证）。
3. **生产零接触（`NO_PROD_WRITE`）**：严禁直连生产 ERP 写库；只消费只读导出表或受控只读连接器。
4. **数字确定性（`NO_LLM_MATH`）**：严禁由大模型心算金额、毛利、退货率或库存估值；全部通过 `smb` CLI / 本地 API / MCP 只读工具查询，缺证严格保留“待核”（`NULL ≠ 0`）。
5. **隐私不出本机（`SANITIZE_BEFORE_FEEDBACK`）**：任何提交给开发者的故障单，严禁包含真实公司名、门店名、商品名、人名、手机号、真实金额、订单号、凭据或本机家目录路径。
6. **诚实汇报（`HONEST_STATUS`）**：交付时如实说明已接入表清单、覆盖日期、已点亮视角与待核/锁定项，绝不夸大。

---

### 阶段 1：零依赖环境体检与自动拉取官方代码

- **官方开源仓库地址**：`https://github.com/shangmao-bot/shangmao-bot.git`
- **官方国内高速镜像站（直连 GitHub 慢或超时时优先使用，免翻墙 HTTPS 直连）**：`https://xinjingxiao.com/zhuoke/`
  - 最新完整包直链：`https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip`
  - 版本与 SHA-256 校验清单：`https://xinjingxiao.com/zhuoke/latest/latest.json`
  - 在线/离线演示页：`https://xinjingxiao.com/zhuoke/latest/offline-demo.html`
- **官方维护与自动报障仓库**：`shangmao-bot/shangmao-bot`
- **默认检出版本**：最新稳定发布 Tag（必须筛选 **`v1.*`**，不要误切历史 `v2.1.*` 标签）。

1. **先拉取官方代码（若当前目录尚无 `./shangmao-bot/.git` 且当前目录本身不是代码根目录）**：
   - **优先方式 A（可顺畅访问 GitHub 时）**：
     - **Windows（PowerShell）**：
       ```powershell
       git clone https://github.com/shangmao-bot/shangmao-bot.git shangmao-bot
       Set-Location shangmao-bot
       $LATEST_TAG = (git tag -l "v1.*" --sort=-v:refname | Select-Object -First 1)
       if ($LATEST_TAG) { git checkout $LATEST_TAG }
       ```
     - **macOS / Linux（bash / zsh）**：
       ```sh
       git clone https://github.com/shangmao-bot/shangmao-bot.git shangmao-bot
       cd shangmao-bot
       LATEST_TAG=$(git tag -l "v1.*" --sort=-v:refname | head -n 1)
       [ -n "$LATEST_TAG" ] && git checkout "$LATEST_TAG"
       ```
   - **国内高速兜底方式 B（若 `git clone` 慢或超时，直接拉取官方国内镜像并校验 SHA-256）**：
     - **Windows（PowerShell）**：
       ```powershell
       $meta = Invoke-RestMethod "https://xinjingxiao.com/zhuoke/latest/latest.json"
       Invoke-WebRequest "https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip" -OutFile "zhuoke-ai-latest.zip"
       if ((Get-FileHash "zhuoke-ai-latest.zip" -Algorithm SHA256).Hash.ToLower() -ne $meta.latest_files."zhuoke-ai-latest.zip".sha256) { throw "SHA-256 校验失败" }
       Expand-Archive -Path "zhuoke-ai-latest.zip" -DestinationPath "shangmao-bot" -Force
       Set-Location shangmao-bot
       ```
     - **macOS / Linux（bash / zsh）**：
       ```sh
       curl -fsSL "https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip" -o zhuoke-ai-latest.zip
       EXPECTED=$(curl -fsSL "https://xinjingxiao.com/zhuoke/latest/latest.json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["latest_files"]["zhuoke-ai-latest.zip"]["sha256"])')
       ACTUAL=$(shasum -a 256 zhuoke-ai-latest.zip 2>/dev/null | awk '{print $1}' || sha256sum zhuoke-ai-latest.zip | awk '{print $1}')
       [ "$ACTUAL" = "$EXPECTED" ] || { echo "SHA-256 校验失败"; exit 1; }
       unzip -q -o zhuoke-ai-latest.zip -d shangmao-bot && cd shangmao-bot
       ```
   - 若代码已存在，先执行「阶段 4」检查是否有新版本热更新。
2. **运行零依赖只读环境体检脚本（绝不静默装软件，先出体检 JSON 再向老板确认补装）**：
   - **Windows（PowerShell）**：`powershell -ExecutionPolicy Bypass -File scripts/preflight.ps1`
   - **macOS / Linux**：`bash scripts/preflight.sh`
   - 根据体检 JSON 逐项确认：
     - **缺少核心工具**（征得老板同意后安装）：Windows 可用 `winget install Git.Git astral-sh.uv Docker.DockerDesktop`（装完重开终端并启动 Docker Desktop）；macOS 可用 `brew install git uv` 并启动 Docker Desktop（也支持免 Docker 复用本机 PostgreSQL 16 + `pgvector` + `pg_trgm`，见 `START_HERE.md` 路径 B）。
     - **环境卫生**：若体检提示 `pythonpath_or_pythonhome_set: true`，执行 `uv` 前先在当前终端清理 `PYTHONPATH` / `PYTHONHOME`（macOS/Linux：`unset PYTHONPATH PYTHONHOME __PYVENV_LAUNCHER__`；PowerShell：`Remove-Item Env:PYTHONPATH,Env:PYTHONHOME -ErrorAction SilentlyContinue`），防止多版本 Python 污染虚拟环境。
     - **国内 PyPI 镜像加速（可选，经老板确认临时生效，不改全局配置）**：若直连 PyPI 慢，可在 `uv sync` 前临时设置 `UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`（仍受 `uv.lock` 哈希校验保护）。

---

### 阶段 2：隔离建库、一键安全持久化（`runtime.env`）与立即呈现

> **统一口径**：数据库端口**只使用 `SMB_PG_PORT`**（请勿与旧变量混用冲突）；Compose 项目名使用 `SMB_COMPOSE_PROJECT`（默认兼容 `shangmao-bot`，多实例隔离时指定独立名称如 `dealer_ai_advisor`）。所有持久化凭据与端口由 `smb setup-security` 原子写入受信任实例目录（`$SHANGMAO_HOME/runtime.env` 或 `~/.shangmao/runtime.env`，权限 `0600`），重启终端或重启电脑后依然生效，绝不向对话打印密码。

1. **安装依赖、预生成实例 `runtime.env` 并拉起隔离数据库**（将 `<空闲PG端口>` 替换为体检脚本给出的 `suggested_pg_port`，如 `5433` 或 `5434`）：
   - **Windows（PowerShell）**：
     ```powershell
     uv sync
     $env:SMB_PG_PORT = "5433"
     $env:SMB_COMPOSE_PROJECT = "dealer_ai_advisor"
     uv run smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor --skip-db-alter
     docker compose -p dealer_ai_advisor up -d --wait
     uv run smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor
     uv run smb db upgrade
     uv run smb init
     uv run smb doctor
     ```
   - **macOS / Linux（bash / zsh）**：
     ```sh
     uv sync
     export SMB_PG_PORT=5433
     export SMB_COMPOSE_PROJECT=dealer_ai_advisor
     uv run smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor --skip-db-alter
     docker compose -p dealer_ai_advisor up -d --wait
     uv run smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor
     uv run smb db upgrade
     uv run smb init
     uv run smb doctor
     ```
   - > **说明**：Docker 的 `POSTGRES_PASSWORD` / `SMB_PG_APP_PASSWORD` 仅在首次初始化空数据卷时生效；二次执行 `uv run smb setup-security` 会自动连接数据库执行 `ALTER ROLE` 同步强口令并验连（若已有强口令则幂等跳过，绝不锁死），同时持久化 48+ 字节 `SMB_LINK_SECRET`（彻底避免电子回单 503 与 `--lan` 弱口令拦截）。
2. **可选增强配置（按老板需求逐项询问，可追加写入同一 `runtime.env` 或终端环境变量）**：
   - **内置「啄客AI 参谋鸟」网页对话机器人 & 可选大模型润色**（不配 LLM Key 亦可 100% 纯本地确定性秒答）：如需开启网页参谋大白话润色或 AI 对话定制看板，可配置 `SMB_LLM_BASE_URL`、`SMB_LLM_MODEL`、`SMB_LLM_API_KEY`（支持 DeepSeek / 通义千问 / 豆包等 OpenAI 兼容国内合规接口）。仅在未开启 `SMB_ZERO_EGRESS=1` 且租户锁非纯本地零出网时生效；外发内容仅含脱敏后的白名单统计摘要（绝不含毛利、进价、门店与商品真名及用户原话），返回后必经 Verifier 2.0 逐数字与分句方向复核。
   - **群机器人每日早晚报定时推送**：启动 `smb serve`（非演示模式）时后台 APScheduler 定时调度器**自动挂载并由 PG 咨询锁防重推**，默认每天 `08:30` 早报、`20:30` 晚报（可通过 `SMB_IM_MORNING_TIME=HH:MM`、`SMB_IM_EVENING_TIME=HH:MM` 调整），在驾驶舱「账号权限 → 群早晚报推送」配置企微/飞书/钉钉群机器人 Webhook 即可生效（可通过 `GET /api/admin/scheduler/status` 查运行状态）。
   - **国内代理下检查官方热更新**：如需经本机代理拉取 GitHub 官方更新，可设置 `SMB_UPDATE_HTTPS_PROXY=http://127.0.0.1:<代理端口>`（仅对官方白名单域名生效，自定义源严守 SSRF 拦截）。
3. **按用户意图启动呈现（内置「啄客AI 参谋鸟」开箱即用，支持 PC 驾驶舱、手机 `/m` 与 `/v2`）**：
   - **模式 A（本机交互演示模式，零公司名全功能数据）**：
     - **Windows（PowerShell）**：
       ```powershell
       uv run smb seed-demo
       $env:SMB_DEMO_MODE = "1"
       uv run smb serve --host 127.0.0.1 --port 8000
       ```
     - **macOS / Linux**：
       ```sh
       uv run smb seed-demo
       SMB_DEMO_MODE=1 uv run smb serve --host 127.0.0.1 --port 8000
       ```
     - 提示用户用本机浏览器打开 `http://127.0.0.1:8000/cockpit?demo=1`（点右下角或顶栏「参谋鸟」图标即可直接对话查数并点开中文原单；如需发送离线单文件演示包给他人双击查看，可运行 `uv run python scripts/export_standalone_demo_html.py` 现场生成）。
   - **模式 B（接入真实企业，人机分离设密码）**：
     - 若刚在同一终端跑过模式 A，先清除演示开关（Windows PowerShell：`Remove-Item Env:SMB_DEMO_MODE -ErrorAction SilentlyContinue`；macOS / Linux：`unset SMB_DEMO_MODE`）；
     - 运行 `uv run smb serve --host 127.0.0.1 --port 8000`（已执行 `smb setup-security` 落盘强口令与 `SMB_LINK_SECRET` 至 `runtime.env` 后，需要同公司 Wi-Fi 手机扫码可直接加 `--lan`；单进程内置参谋对话频控单用户 10 次/分、并发上限 6，若前置 Nginx 反代或多 worker 部署请在反代层补按真实客户端 IP 限流）；
     - 告知用户在**部署本机浏览器**打开 `http://127.0.0.1:8000/setup`，**亲自输入老板账号密码**（若此前已导入唯一企业账套数据，保持 `default` 服务端会自动对齐该账套；建号接口仅放行本机回环请求防局域网抢注），完成后进入「阶段 3」。

---

### 阶段 3：扫描当前文件夹导表 / 引导 ERP 只读接入与对账交付

1. **自动扫描上级工作文件夹**（排除 `shangmao-bot/` 代码目录）中的 `.xlsx` / `.csv` / `.json` / `.jsonl`，执行 `uv run smb connectors list` 自动匹配内置适配器：
   - 舟谱云管家 / ERP → `zhoupu-erp`
   - 拉卡拉（云掌柜 B2B / 云收银 / 离线快照 CSV / 原始 JSONL）→ `lakala-yunzhanggui`
   - 勤策 SFA → `qince-sfa`
   - 管家婆 / 金蝶 / 畅捷通 / 订货宝等任意可导表系统 → `generic-l1-erp` / `generic-l3-settlement`
2. **若暂无导表**：参照 `docs/vendor-onboarding.md` 告知经办人先导出“销售明细 + 库存查询 + 客户档案”放进当前文件夹即可起步；路线 E 连接器则引导用户在本机终端执行 `uv run smb connectors login <id>` 自行登录，AI 绝不经手密码。
3. **强制契约三步入库**：
   - ① 抽 1 张正常原单与 1 张退货/例外原单请经办人核对账套与金额单位（元/分）→ 执行 `smb connectors configure` 落盘确认；
   - ② 先运行 `uv run smb connectors run <connector_id> --tenant <tenant_id> --dir <相对导表目录> --dry-run` 检查 `ContractReport` 非 `blocked`；
   - ③ 正式导入并复核回执行数、批次号与待核项。
4. **验证并大白话汇报**：核查 `/healthz` 为 `ok`、驾驶舱与统一预警雷达正常加载，向老板给出本机网址、已接入表清单、覆盖日期、已发现预警条数及金额。

---

### 阶段 4：跨平台安全热更新协议（Hot-Update Loop）

当用户说“检查更新 / 热更新”或启动巡检发现新版本时执行：

1. **看板包免重启热更新**：在 PC 驾驶舱右上角「📦 看板更新」拉取官方 Ed25519 签名看板包，免重启生效并支持原子回滚。
2. **核心代码安全热更新（Windows & macOS 通用）**：
   - **Step 1 检查远端新 Tag**：
     - **Windows（PowerShell）**：
       ```powershell
       git fetch --tags origin
       $LATEST_TAG = (git tag -l "v1.*" --sort=-v:refname | Select-Object -First 1)
       $CURRENT_TAG = (git describe --tags --exact-match 2>$null)
       ```
     - **macOS / Linux**：
       ```sh
       git fetch --tags origin
       LATEST_TAG=$(git tag -l "v1.*" --sort=-v:refname | head -n 1)
       CURRENT_TAG=$(git describe --tags --exact-match 2>/dev/null || git rev-parse --short HEAD)
       ```
     若 `$LATEST_TAG` 与当前版本一致，直接告知用户已是最新版。
   - **Step 2 升级前强制备份数据库（零数据丢失底线）**：
     - 用 `docker ps --filter name=dealer_ai_advisor` 找到本实例 PG 容器名 `<PG_CONTAINER>`；
     - **Windows（PowerShell）**：
       ```powershell
       New-Item -ItemType Directory -Force -Path backups | Out-Null
       $ts = Get-Date -Format "yyyyMMdd_HHmmss"
       docker exec <PG_CONTAINER> pg_dump -U postgres -d shangmao | Out-File -Encoding utf8 "backups/pre_update_$ts.sql"
       ```
     - **macOS / Linux**：
       ```sh
       mkdir -p backups
       docker exec <PG_CONTAINER> pg_dump -U postgres -d shangmao > "backups/pre_update_$(date +%Y%m%d_%H%M%S).sql"
       ```
   - **Step 3 拉取新版并热迁移**：
     ```sh
     git checkout <LATEST_TAG>
     uv sync
     uv run smb db upgrade
     ```
   - **Step 4 重启服务并验收**：重启 `smb serve`，验证 `/healthz` 与驾驶舱无报错，向用户大白话汇报更新内容。
   - **Step 5 失败立刻回滚**：一旦迁移或启动失败，立即切回旧版 Tag 并从 `backups/pre_update_*.sql` 恢复数据库，先恢复业务可用，再自动执行「阶段 5」反馈给开发者！

---

### 阶段 5：代码故障自动脱敏回传开发者协议（Auto-Feedback Loop）

当 AI 在安装、更新、连接器解析、新 ERP 表头映射或运行中遇到**程序代码 Bug 或未适配格式**时：

1. **采集最小诊断信息（严禁采集真实业务行）**：
   - 产品版本号（`git describe --tags --always`）、操作系统（Windows/macOS/Linux）、Python 与 PG 版本；
   - 出错命令或接口路径、异常类型与脱敏堆栈；
   - 若为新 ERP 表头不兼容：**只提取表头列名 + 1～2 行完全虚构的合成样例数据**（如 `示例便利店A / 示例绿茶500ml / 100.00`）。
2. **强制脱敏扫雷（0 敏感残留才能提交）**：
   - 抹除全部家目录用户名与绝对路径（统一替换为 `<HOME>/`）；
   - 抹除全部企业名、门店名、商品真实品牌名、人名、手机号、邮箱、IP、订单号、真实金额、Token、密码与 `.env`；
   - 将待提交文本放入临时目录（例如 `./.tmp_feedback`），运行内置扫描确认 **`0 项需处理`**：
     ```sh
     uv run python scripts/check_public_surface.py ./.tmp_feedback
     ```
3. **向用户展示脱敏摘要并征得一键确认**，确保用户亲眼确认不含任何商业机密。
4. **提交至官方维护仓库 `shangmao-bot/shangmao-bot`**：
   - **方式 A（本机已安装并登录 `gh` CLI）**：经用户确认后执行：
     ```sh
     gh issue create --repo shangmao-bot/shangmao-bot --label "bug,ai-auto-feedback" --title "[v1.2.0 自动反馈] <一句话概括程序报错或待适配ERP表头>" --body-file ./.tmp_feedback/feedback.md
     ```
     成功后清理 `./.tmp_feedback` 并把 Issue 链接发给用户。
   - **方式 B（本机未登录 `gh`）**：在当前工作文件夹保存 `待提交开发者故障单_已脱敏.md`（清理临时目录），同时给出一键打开的新建 Issue 链接 `https://github.com/shangmao-bot/shangmao-bot/issues/new?labels=bug`，请用户粘贴提交。
   - **维护闭环**：开发者修完并发布补丁 Tag 后，用户下次对 AI 说“帮我热更新”，即按「阶段 4」自动拉回修复！
