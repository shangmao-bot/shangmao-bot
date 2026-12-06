# 啄客AI · 经销商生意洞察管家（新经销旗下AI产品 · v1.6.2 开源正式版）

> **一份文档，两位读者；Windows 与苹果 Mac 电脑通用**：
> - **给经销商老板 / 经办人**：花 2 分钟看完「第一部分」。想先看效果，直接双击 GitHub Release 下载包里的 **`打开看演示_啄客AI_v1.6.2.html`**（或 `zhuoke-ai-v1.6.2-offline-demo.html`，不联网、不装软件、不需要任何 IP 地址；若仅克隆了源码仓库，可让 AI 跑一行命令现场生成）；想接自己公司 ERP 真正用起来，**只需把仓库地址交给你的 AI 助手，告诉它你用的 ERP 系统，按你偏好选择“免 F12 弹窗亲手登录”或“发账号密码极速托管”，它就能免 Docker 全自动装好并把数据拉进本地看板**。
> - **给 AI 助手（WorkBuddy / DeepSeek / Cursor / Claude Code / Codex / Antigravity 等）**：请**先读「第二部分 · 0. 最高准则：指挥官意图」**再执行后续步骤——明确最终要把老板真实 ERP 数据安全拉进本地库并点亮真实看板；优先调用 `smb` 现成能力，遇到手册未穷举的现场状况时，在严守五条安全铁律（并遵循 6 条工程规范）的前提下**自主评估与破局实现**，只在必须真人操作（输密码/过滑块/扫码/确认口径）时请老板出手。

---

## 第一部分：给经销商老板 / 经办人看（2 分钟大白话）

### 1. 两种用法一眼分清（零门槛，不挑电脑）

| 你现在想干什么 | 怎么做（Windows 和苹果 Mac 电脑都一样） | 需要装软件或看懂技术吗？ |
|---|---|---|
| **① 先看效果、体验全部看板与预警** | 直接打开国内高速镜像站 **[https://xinjingxiao.com/zhuoke/](https://xinjingxiao.com/zhuoke/)** 点「在线打开演示」，或双击下载包里的 **`打开看演示_啄客AI_v1.6.2.html`**，用浏览器直接打开就能点！ | **完全不用！** 离线单文件，不依赖任何人电脑的 IP，零真实公司名，内置「啄客AI 参谋鸟」对话机器人、UI 2.0 浅/深双主题、10 大视角 + 5 类预警雷达 + 电子小票全可交互体验。 |
| **② 接入自己公司的 ERP 真正用起来** | 把仓库地址或本文件夹交给你的 AI 助手，告诉它你用的 ERP（内置 10 套只读抓取器：舟谱/拉卡拉/中科 B2B/助航/管家婆 A8 一键就绪；益分销/用友 T+/好业财首次抓会话；勤策/来肯蜂翅实验性或走导表）即可（国内打不开 GitHub 时 AI 会自动走官方国内镜像站 `https://xinjingxiao.com/zhuoke/` 下载）。 | **不用懂代码、不用装 Docker Desktop、不用管理员权限、也不用一张张手导表！** AI 会自动内置拉起便携本地 PostgreSQL 16 数据库（Windows 仅约 22.5 MB）并调用内置只读抓取器一键自动拉取（支持弹本机登录窗亲手输密码，或授权 AI 托管换 14 天令牌；遇滑块随手一滑即可），拉完立刻在本地浏览器看真实经营看板。 |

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
3. **明文密码绝不落盘、绝不进日志，提供「零对话密码」与「授权托管」双轨**：内置只读抓取器只在你本机内存里换取只读令牌（例如舟谱约 14 天 JWT，原子 `0600` 写入本机私有缓存），明文密码绝不写入仓库、配置、命令行参数或日志。不想把密码发进云端 AI 对话框的老板，直接选「弹窗自己输（`--manual`）」或「本地终端无回显输入」即可；选择在对话框直接发密码托管的老板，须知晓对话内容会经过当前 AI 平台会话记录（建议用只读子账号或在抓完 14 天令牌后改密）。
4. **老板与业务员严格分权，算账绝不靠 AI 瞎猜**：业务员登录只能看到自己片区的门店与销量，**数据库底层强锁死进价、成本与毛利列，绝对看不到也查不到**；所有数字由数据库精准硬算（1 分钱守恒），缺报表、缺成本、缺库存就老实标“待核”，绝不胡乱填 0。

### 4. 三步极简上手（给 AI 一个仓库地址就能全自动拉数出看板）

1. **第一步**：打开你电脑上的 AI 助手（WorkBuddy / Cursor / Claude Code / Codex / Antigravity 等），新建或选定任意空文件夹作为工作目录。
2. **第二步**：直接把官方仓库地址（`https://github.com/shangmao-bot/shangmao-bot` 或国内镜像 `https://xinjingxiao.com/zhuoke/`）发给它，说一句：
   > 请拉取这个仓库到本地并完整阅读《啄客AI_项目说明与AI自动部署指南.md》，帮我自动装好本地环境，并把我们公司的 ERP 数据自动拉进来打开看板。
3. **第三步**：AI 装完本地环境后会主动问你用的是哪家 ERP（内置 10 套只读抓取器：5 家一键就绪 + 3 家首次抓会话 + 2 家实验性），并让你二选一——**弹窗亲手登录（密码不进聊天窗口）**，或**直接发账号密码由 AI 一键托管换 14 天令牌**（如舟谱遇到滑块验证码，只需在弹出的浏览器窗口里随手拖一下），几分钟就能直接打开本机看板！

### 5. 日常怎么刷新、热更新和自动找开发者修 Bug？

只需把对应的一句话发给你的 AI 助手：
- **导了新表刷新数据**：`我把最新导出的表放进文件夹了，帮我增量导入并核对。`
- **拉取官方热更新（获取新功能与修复）**：`帮我检查并热更新到最新版啄客AI。`（升级前 AI 会先自动备份你的本地数据库，失败自动恢复，零数据丢失风险。）
- **遇到代码报错自动找开发者维护**：`按说明书把刚才的报错彻底脱敏后反馈给开发者。`（AI 会把你的公司名、客户名、商品、金额、单号、电脑路径全部抹干净，给你预览确认后发给开发者；修完发版后你再让 AI 拉一次热更新就自动好了！）

---

## 第二部分：给 AI 助手看（跨平台 Windows + macOS 自动执行与维护协议）

### 0. 最高准则：指挥官意图（Commander's Intent — 统领全流程）

> **致执行本说明书的 AI 代理（DeepSeek / WorkBuddy / Claude / Cursor / Codex 等）**：任何操作手册都不可能提前预判每台电脑的环境、每家 ERP 的接口改版或现场突发限流。**下文具体命令是“推荐打法”，而本节“指挥官意图”是你在现场做一切自主决策的最高准绳。**

1. **我们要达成的最终业务目标（End State）**：
   - 在老板当前这台电脑上，把老板授权的真实 ERP 经营数据安全、只读、准确地拉进本地 PostgreSQL 数据库，点亮能打开、能追原单、能辅助经营决策的本地看板。
   - **只有老板在浏览器里看到真实业务数据且数字口径诚实可核，任务才算闭环**；仅仅“把代码拉下来”“装完依赖”或“跑通合成演示数据”都不是终点。
2. **你可以直接动用的方法与工具箱（Preferred Means）**：
   - 优先复用仓库现成能力：`scripts/preflight.*` 体检 → `smb setup-security` 隔离建库 → `smb fetch list|login|run`（内置 10 套只读抓取器；优先系统原生桌面登录窗 `--manual` 由老板亲自登录；次选老板主动从本人常用浏览器复制交出的 `--token-stdin` 14 天令牌，或老板知情授权后经父进程内存管道/`read -s`/0600 临时文件重定向传入 `--creds-stdin`，禁止 `echo` 拼接进 shell 历史）→ 1 分钱守恒转译器与 `fetchers/_shared/readonly_guard.py` 只读守卫；仅当目标 ERP 暂未内置或接口临时受阻时，经老板同意再走 `smb connectors` 导表兜底。
3. **遇到手册没写明的突发状况时，如何自主评估与破局（Autonomous Field Judgment）**：
   - **明确授权**：当遇到文档未覆盖的报错、接口限流、分页异常、字段改名、环境缺包或新 ERP 时，**绝不僵化卡死、绝不推诿摆烂，你有权也有责结合现场真实证据自行评估最佳路径并落地解决**：
     1. **读现场真证据**：先看真实报错原文、接口返回、数据库状态与日志，定位真根因再动手，不靠猜；
     2. **化大为小、先亮最小闭环**：例如 90 天拉取过慢或触发 ERP 服务端限流/超时，应自主改用 7～30 天或按 7 天分段先把看板点亮，再增量补齐历史；端口/容器被占就自动切隔离端口与独立实例目录；
     3. **受控现场适配与兜底**：若遇到仓库尚未内置的新 ERP，或已有系统需要扩展缺失板块（应收/回款/采购/效期/费用/盘点），**请先完整阅读 [《ERP 只读数据拉取、8 表标准契约与 AI 自主适配完全手册》](docs/erp-fetch-playbook.md)**（内含 10 套真实快消/财务系统总结出的 6 大抓数范式、给低等级模型的 4 问分流决策树、8 张标准 CSV 字段字典与 8 条保命红线；舟谱 11 接口字段详见 [fetchers/zhoupu/API_SPEC.md](fetchers/zhoupu/API_SPEC.md)）。现场修补或编写新只读脚本时，**必须显式引入 `fetchers/_shared/readonly_guard.py`（`assert_readonly_request` + `validate_http_url`）、严禁向未确认只读端点发写动词，且入库前必跑 `--dry-run` 核验只读安全与字段覆盖**；若弹窗或抓取受阻，经老板同意再切 `--token-stdin`（由老板主动提供）或 `smb connectors` 导表兜底；
     4. **只把真正需要真人的环节交给老板**：所有技术排查、参数调整、重试与适配尽量自己消化，只有必须由老板本人完成的动作（告知 ERP 系统、输入账号密码、手动完成滑块/短信/扫码验证、确认财务口径）才用简洁大白话请老板配合。
4. **无论如何自主变通都绝不可逾越的五条安全铁律（Hard Boundaries）**：
   1. **只读不写生产 ERP**：绝不调用增删改/审批/过账/作废接口，新建或修补脚本必须经过 `readonly_guard.py` 校验；
   2. **数据不出机、凭据零泄露、严禁偷读无关目录或浏览器 Cookie 库**：密码与令牌绝不进命令行参数、`echo` 历史、仓库或日志，只读令牌原子 `0600` 落盘；严禁擅自扫描复用无关旧业务目录，也严禁自动扫描/提取用户任何浏览器或 Profile 的 Cookie 库（`--token-stdin` 仅接受老板本人主动复制交出的令牌）；
   3. **绝不绕过验证码、严禁无痕或 AI 内置浏览器过滑块**：**绝对禁止弹出无痕/隐私浏览器（Incognito / InPrivate）、AI 助手内置浏览器（如 WorkBuddy 内置浏览器）或 Playwright 自动化浏览器让老板过滑块！** 遇到需要网页登录/滑块/扫码的 ERP，**必须首选已关闭无痕模式的系统原生非无痕桌面登录窗（`--manual`，macOS `WKWebView` / Windows Edge `WebView2`，登完零 F12 自动取牌抓数），若遇风控再唤起电脑原生默认正常浏览器（Edge/Chrome/Safari 正常窗口）+ `--token-stdin`**，由真人完成验证，绝不编写破解验证码或反检测伪装脚本；
   4. **算账 100% 确定性、`NULL ≠ 0`**：严禁大模型心算金额与毛利，缺成本/缺退货/缺库存一律老实标「待核」，金额按分守恒；
   5. **五级状态诚实汇报**：做到哪一步就说哪一步，绝不把本地装好或拉数成功吹成“客户可交付 / 对账无误”。

---

### 1. 落地执行的 6 条工程规范（与上方五条安全铁律配套）

1. **跨平台零路径假设与零仓库 `.env`（`CROSS_PLATFORM_CWD`）**：
   - 开始前必须先探测当前 OS（Windows vs macOS/Linux）和**当前工作目录**（Windows PowerShell: `(Get-Location).Path`；macOS/Linux: `pwd`）。
   - **严禁在代码仓库内建 `.env`**：程序底层遵循安全红线**不自动读取 `.env`**（防止凭据误提交至 Git）。持久化端口、强数据库口令与 `SMB_LINK_SECRET` 一律通过 `uv run smb setup-security` 写入受信任实例目录（`$SHANGMAO_HOME/runtime.env` 或 `~/.shangmao/runtime.env`，权限 `0600`），启动时由 CLI 自动按白名单加载（且进程环境变量优先于 `runtime.env`）。
   - 所有导表扫描与导出备份一律基于**当前工作目录相对路径**，严禁写死他人机器的绝对路径或把 `127.0.0.1` 当成可发给外人的公网地址。
2. **凭据零落盘、零命令行参数、双轨诚实授权（`SECRET_ZERO_LEAK`）**：
   - **严禁将任何密码写入代码仓库、Git 提交、命令行 `--password` 参数、shell 历史（`~/.zsh_history`）、日志文件或故障反馈单**。
   - **接入老板 ERP 时提供两条透明轨道，绝不欺瞒也绝不推诿**：
     - **轨道 A（老板知情授权·极速一键托管）**：若老板希望省事，直接把 ERP 系统与账号密码发给 AI，须先诚实告知“聊天窗口发出的密码会经过当前云端 AI 平台会话记录，建议优先用只读子账号或在抓完 14 天令牌后改密”；AI 拿到后**必须经 `--creds-stdin` JSON 管道一次性传入 `uv run smb fetch run`**（严禁在命令行中写 `SMB_ERP_PASSWORD="明文"` 留下 shell 历史），换取原子 `0600` 只读令牌后立刻丢弃明文密码。
     - **轨道 B（零对话密码模式，最高安全推荐 · 硬纪律：严禁无痕或 AI 内置浏览器）**：**严禁让 WorkBuddy 等 AI 弹无痕或内置浏览器登录**（阿里云滑块必失败）！必须二选一：① **首选免 F12 自动抓牌**：直接运行 `uv run smb fetch run zhoupu --tenant <租户> --days 30 --manual` 弹出**非无痕**系统原生桌面登录窗（已默认 `private_mode=False` + 独立 `storage_path`），老板亲登并手拖滑块后**程序当场自动拿 14 天令牌并拉数入库，无需老板按 F12 复制**；② **兜底外置原生浏览器**：仅当非无痕 `--manual` 桌面窗仍遇风控拦截时，才唤起电脑默认正常浏览器打开登录页（Windows PowerShell：`Start-Process "https://portal.zhoupudata.com/saas/tologin"`；macOS：`open "https://portal.zhoupudata.com/saas/tologin"`），老板亲登并手拖滑块后按提示复制 `authorization` 经 `Get-Clipboard | uv run smb fetch run zhoupu --tenant <租户> --days 30 --token-stdin`（Windows）或 `pbpaste | ...`（macOS）导入（严禁 AI 扫描浏览器 Cookie 库）；③ 或引导老板在本地终端运行 `uv run smb fetch run <系统> --tenant <租户> --days 30` 触发无回显交互输入，AI 全程不接触明文密码。
   - **遇滑块/短信验证码的硬纪律（禁止无痕）**：遇到滑块/短信验证码时**绝不自动绕过，也绝不用无痕/AI 内置浏览器重试**！首选非无痕 `--manual`（登完自动抓牌免 F12），仅若受阻再切回 `Start-Process`/`open` 原生正常浏览器 + `--token-stdin`，由老板手动拖过滑块后程序自动继续。
   - 首次初始化本机工作台老板账号可引导老板在部署本机浏览器打开 `http://127.0.0.1:<端口>/setup` 完成（仅放行本机回环连接防局域网抢注）。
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
       $ProgressPreference = "SilentlyContinue"
       $meta = Invoke-RestMethod "https://xinjingxiao.com/zhuoke/latest/latest.json"
       Invoke-WebRequest "https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip" -OutFile "zhuoke-ai-latest.zip" -UseBasicParsing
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
     - **缺少核心工具**（征得老板同意后安装）：Windows 只需 `winget install astral-sh.uv`（已内置免 Docker PostgreSQL 16，**不要安装、也不要要求老板启动 Docker Desktop**；若需 git 可加 `Git.Git`）；macOS 只需 `brew install uv`（若需 git 可加 `git`）。
     - **环境卫生**：若体检提示 `pythonpath_or_pythonhome_set: true`，执行 `uv` 前先在当前终端清理 `PYTHONPATH` / `PYTHONHOME`（macOS/Linux：`unset PYTHONPATH PYTHONHOME __PYVENV_LAUNCHER__`；PowerShell：`Remove-Item Env:PYTHONPATH,Env:PYTHONHOME -ErrorAction SilentlyContinue`），防止多版本 Python 污染虚拟环境。
     - **国内 PyPI 镜像加速（可选，经老板确认临时生效，不改全局配置）**：若直连 PyPI 慢，可在 `uv sync` 前临时设置 `UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`（仍受 `uv.lock` 哈希校验保护）。

---

### 阶段 2：免 Docker 隔离建库、一键安全持久化（`runtime.env`）与立即呈现

> **统一口径**：数据库端口**只使用 `SMB_PG_PORT`**（请勿与旧变量混用冲突）。所有持久化凭据与端口由 `smb setup-security` 原子写入受信任实例目录（`$SHANGMAO_HOME/runtime.env` 或 `~/.shangmao/runtime.env`，权限 `0600`），重启终端或重启电脑后依然生效，绝不向对话打印密码。**默认全部走免 Docker 便携原生 PostgreSQL 16（`uv run smb db start`），仅在明确已有 Docker/PostgreSQL 服务时才可选改用外部/Docker 实例。**

1. **安装依赖、预生成实例 `runtime.env` 并免 Docker 一键拉起本地 PostgreSQL 16**（将 `5433` 替换为体检脚本给出的 `suggested_pg_port`，如 `5433` 或 `5434`）：
   - **Windows（PowerShell）**：
     ```powershell
     uv sync
     $env:SMB_PG_PORT = "5433"
     uv run smb setup-security --pg-port 5433 --skip-db-alter
     uv run smb db start --pg-port 5433
     uv run smb setup-security --pg-port 5433
     uv run smb db upgrade
     uv run smb init
     uv run smb doctor
     ```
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
   - > **工作原理与安全说明**：`uv run smb db start` 首次运行时自动从阿里云 Maven（失败回退 Maven Central）下载官方便携 PostgreSQL 16.16.0 并校验固定 SHA-256，在实例目录下初始化 UTF-8 数据目录并仅绑定 `127.0.0.1:<端口>`、自动创建 `smb_app`/`smb_staff`/`smb_sales` 受限角色（完整保留 `FORCE ROW LEVEL SECURITY` 列与行级硬隔离；无 `pgvector` 时向量备用列自动降级为 `TEXT`，0 业务功能损失）。日常启停可用 `uv run smb db stop` / `uv run smb db status`。
   - > **可选服务器/Docker 模式（仅高级用户自选，老板电脑无需使用，也不要要求老板装 Docker Desktop）**：若本机或服务器已运行 Docker Compose（可用 `SMB_COMPOSE_PROJECT=dealer_ai_advisor` 隔离多实例）或已有本机 PostgreSQL 16，也可改用 Docker 隔离起库（仍须严格先落盘再 `ALTER ROLE`）：
     > ```sh
     > uv run smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor --skip-db-alter
     > docker compose -p dealer_ai_advisor up -d --wait
     > uv run smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor
     > ```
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

### 阶段 3：一键自动拉取 ERP 数据并自动入库（内置 10 套只读抓取器，按成熟度透明分级）

> **致 AI 助手（关键执行要求）**：本仓库 `fetchers/` 与 `smb fetch` 已正式内置 **10 套 ERP 只读抓取器**并打通了自动入库本地 PostgreSQL 的完整链路。**严禁再回复“代码没实现 / 只是骨架”，严禁自行重写空壳脚本，严禁一上来甩 10 道问卷或逼老板手工导 6 张表！** 同时必须如实说明各系统的成熟度分级，不把实验性抓取器夸大为全自动稳定就绪。

1. **先查看内置 10 套 ERP 抓取器成熟度分级并主动询问老板**：
   ```sh
   uv run smb fetch list
   ```
   - **一键就绪（5 家）**：
     - **`zhoupu`（舟谱云管家 / 舟谱 ERP）**：首选非无痕 `--manual` 原生桌面窗（已关闭无痕 `private_mode=False`，macOS WKWebView / Windows WebView2，老板亲登+拖滑块后**免 F12 自动取 14 天 JWT 抓数**），受阻时再兜底电脑原生正常浏览器 + `--token-stdin`，**11 个只读接口**一键拉齐 8 张标准表（销售与销退、实时库存+批次效期+可售量、门店、应收快照、资金回款、财务确认采购、支出费用、盘盈盘亏调整；完整路径与字段见 [`fetchers/zhoupu/API_SPEC.md`](fetchers/zhoupu/API_SPEC.md)）；
     - **`lakala`（拉卡拉云掌柜）**：账号 + 密码，纯标准库 RSA 直连换令牌拉订单/库存/客户/汇总；
     - **`zhongke-b2b`（中科 B2B / zksr）**：账号 + 密码，纯标准库直连换 12h 令牌全量拉取；
     - **`zhuhang`（助航 ERP）**：系统地址 + 账号 + 密码，纯标准库 XML 接口拉毛利明细/库存/客户；
     - **`guanjiapo-a8`（管家婆 A8）**：内网 Windows 数据包路径（`--package-path`），安全解压归一化导入。
   - **首次抓会话后自动拉（3 家）**：
     - **`yifenxiao`（益分销）**、**`yonyou-tplus`（用友 T+，需系统地址）**、**`yongyou-haoyecai`（用友好业财）**：首次本机浏览器捕获只读会话（好业财/T+ 需点开销售/库存/客户菜单）后，自动重放只读拉数。
   - **实验性（2 家，稳定生产场景推荐下文 `smb connectors` 导表）**：
     - **`qince`（勤策 SFA）**：需额外安装 `playwright/openpyxl/xlrd/requests`，仅含月度发货汇总（无库存/退货/成本）；
     - **`laiken-fengchi`（来肯蜂翅）**：直登捕获令牌后需补录只读报表接口样本。
   - **遇到上述 10 家以外的未知 ERP（如金蝶/速达/自研/区域财务软件）？** 直接打开 **[《ERP 只读数据拉取、8 表标准契约与 AI 自主适配完全手册》](docs/erp-fetch-playbook.md)**，按 4 问分流决策树套用 6 大已验证范式之一，只需产出标准 8 张 CSV（或先产核心 3 表）即可无缝入库！

   用一句大白话问老板并提供双轨选择：**“请问您用的是上面哪家 ERP？您可以二选一：① 发一句「弹窗自己输」，我直接在您电脑上弹开登录窗由您亲手输密码（密码不进聊天记录，最稳妥）；② 或直接把系统账号密码发给我一键托管拉数（提醒：聊天窗口消息会经过当前 AI 平台会话记录，建议用只读子账号或在抓完 14 天令牌后改密）！”**

2. **按老板所选轨道一键自动拉取并入库**（严禁把明文密码拼进 shell 历史或命令行 `--password` 参数）：
   - **推荐方式 1：零对话密码模式（硬纪律：严禁无痕或 AI 内置浏览器，首选免 F12）**：
     ```sh
     # 首选（免 F12）：弹出系统原生非无痕桌面登录窗（private_mode=False），老板亲登+过滑块后自动取牌拉数：
     uv run smb fetch run zhoupu --tenant default --days 90 --manual

     # 兜底（仅当非无痕 --manual 仍被滑块风控拦截时才用）：唤起电脑原生默认正常浏览器 + --token-stdin：
     #   Windows PowerShell: Start-Process "https://portal.zhoupudata.com/saas/tologin"
     #   macOS:              open "https://portal.zhoupudata.com/saas/tologin"
     # 登录后复制 authorization 令牌，再管道传入：
     #   Windows: Get-Clipboard | uv run smb fetch run zhoupu --tenant default --days 90 --token-stdin
     #   macOS:   pbpaste       | uv run smb fetch run zhoupu --tenant default --days 90 --token-stdin

     # 或由老板在本地终端交互无回显输入（自动 getpass，绝不进 ~/.zsh_history）：
     uv run smb fetch run zhoupu --tenant default --days 90
     ```
   - **推荐方式 2：老板授权极速托管（AI 通过 `--creds-stdin` JSON 管道一次性传入，绝不进 shell history / argv / 日志）**：
     - **macOS / Linux（bash / zsh，演示用 `read -rs` 防入历史）**：
       ```sh
       read -rs ERP_PASS && printf '{"account":"%s","password":"%s"}\n' "<手机号或账号>" "$ERP_PASS" \
         | uv run smb fetch run zhoupu --tenant default --days 90 --creds-stdin
       unset ERP_PASS
       ```
     - **Windows（PowerShell）**：
       ```powershell
       $sec = Read-Host "ERP 密码" -AsSecureString
       $plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
       @{ account = "<手机号或账号>"; password = $plain } | ConvertTo-Json -Compress | uv run smb fetch run zhoupu --tenant default --days 90 --creds-stdin
       Remove-Variable plain, sec -ErrorAction SilentlyContinue
       ```
     （若需系统地址或勤策企业账号，在 JSON 中追加 `"host"` / `"erp_tenant"`；管家婆 A8 使用 `uv run smb fetch run guanjiapo-a8 --tenant default --package-path "<数据包路径>"`。）
   - **遇滑块/短信验证码的硬纪律与顺畅配合（禁止无痕与 AI 内置浏览器，免 F12 优先）**：**严禁弹出无痕浏览器、Playwright 或 WorkBuddy 等 AI 内置浏览器窗口！** 首选用**非无痕 `--manual` 原生桌面窗**（已禁用无痕模式并等待最多 240 秒，登完自动抓牌免 F12）；仅当桌面窗遇风控时才用电脑原生正常浏览器 + `--token-stdin`。打开后提醒老板：“**已经用原生非无痕登录窗打开，麻烦您随手把滑块拖过去，拖完不用按 F12 也不用管，我这边会自动把最近数据全拉下来并导入看板！**”
   - **后续日常刷新（免重输密码）**：舟谱约 14 天有效期内直接跑 `uv run smb fetch run zhoupu --tenant default --days 90` 即可自动复用原子 `0600` 令牌缓存秒拉并幂等增量入库（重复数据零翻倍）！

3. **离线手工导表兜底（仅当老板主动选择导表，或所用 ERP 暂不在 10 家内置清单中时使用）**：
   - 自动扫描上级工作文件夹中的 `.xlsx` / `.csv` / `.json` / `.jsonl`，按 `uv run smb connectors list` 匹配内置文件适配器（`zhoupu-erp`、`lakala-yunzhanggui`、`qince-sfa`、`generic-l1-erp`、`generic-l3-settlement`）执行 `configure` → `--dry-run` → 正式导入；
   - 若已有抓取器产出的标准三表目录，可直接执行 `uv run smb fetch import-bundle <系统> --tenant default --dir <目录>` 一键导入。

4. **验证并大白话汇报**：核查 `/healthz` 为 `ok`、驾驶舱与统一预警雷达已加载真实数据，向老板给出本机网址（如尚未建管理员账号则提示在 `http://127.0.0.1:8000/setup` 建号后即直达 `/cockpit`）、已拉取表清单、覆盖日期、销售/库存/门店行数及待核项说明。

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
     - 若使用默认免 Docker 内置 PG16：先停止服务后把实例 `pg-data` 目录压缩冷备至 `backups/`，再重新执行 `uv run smb db start`；
       ```powershell
       # Windows PowerShell（免 Docker 内置库冷备示例）
       uv run smb db stop
       New-Item -ItemType Directory -Force -Path backups | Out-Null
       $ts = Get-Date -Format "yyyyMMdd_HHmmss"
       $pgData = (uv run smb db status --json | ConvertFrom-Json).data_dir
       Compress-Archive -Path $pgData -DestinationPath "backups/pre_update_pgdata_$ts.zip" -Force
       uv run smb db start
       ```
       ```sh
       # macOS / Linux（免 Docker 内置库冷备示例）
       uv run smb db stop
       mkdir -p backups
       PG_DATA_DIR=$(uv run smb db status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["data_dir"])')
       tar -czf "backups/pre_update_pgdata_$(date +%Y%m%d_%H%M%S).tar.gz" -C "$(dirname "$PG_DATA_DIR")" "$(basename "$PG_DATA_DIR")"
       uv run smb db start
       ```
     - 若本机改为 Docker Compose 部署，可用 `docker exec <PG_CONTAINER> pg_dump -U postgres -d shangmao` 导出 `.sql` 备份。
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
     gh issue create --repo shangmao-bot/shangmao-bot --label "bug,ai-auto-feedback" --title "[v1.6.2 自动反馈] <一句话概括程序报错或待适配ERP表头>" --body-file ./.tmp_feedback/feedback.md
     ```
     成功后清理 `./.tmp_feedback` 并把 Issue 链接发给用户。
   - **方式 B（本机未登录 `gh`）**：在当前工作文件夹保存 `待提交开发者故障单_已脱敏.md`（清理临时目录），同时给出一键打开的新建 Issue 链接 `https://github.com/shangmao-bot/shangmao-bot/issues/new?labels=bug`，请用户粘贴提交。
   - **维护闭环**：开发者修完并发布补丁 Tag 后，用户下次对 AI 说“帮我热更新”，即按「阶段 4」自动拉回修复！
