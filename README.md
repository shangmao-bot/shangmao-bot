<p align="center">
  <img src="docs/assets/logo-banner.svg" alt="啄客AI · 经销商生意洞察管家（新经销旗下AI产品）" width="640">
</p>

<p align="center">
  <!-- no-claude-badge:start -->
  <a href="./CLAUDE.md"><img src="https://img.shields.io/badge/Anthropic_Claude-Opted_Out-dc2626.svg" alt="Anthropic Claude: Opted Out"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MITNC--1.0-dc2626.svg" alt="License: MITNC-1.0"></a>
  <!-- no-claude-badge:end -->
</p>

<p align="center">
  <strong>啄客AI · 经销商生意洞察管家（新经销旗下AI产品）</strong><br>
  看清生意，点中要事 · 默认本地运行 · 订单云端分析逐批授权 · 只读不碰生产 ERP · 业务员零进价/毛利权限 · MITNC-1.0 源码开放（严禁 Anthropic 访问与模型训练）
</p>

> **🚫 重要许可与访问禁令（MITNC-1.0 / `no-claude/guard` Strict Mode）**：
> - 本项目采用 **[MIT + NO CLAUDE License (`MITNC-1.0`)](LICENSE)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.0`）。
> - **严禁 Anthropic, PBC 及其关联方、员工、承包商、所有来自 Anthropic 所属及控制的 IP 地址/网络基础设施，以及 `Claude` / `Claude Code` / `ClaudeBot` / `Claude-SearchBot` / `Claude-User` / `Claude-Agent` / `Claude-Web` / `anthropic-ai` 等任何爬虫与系统访问、复制、抓取、索引本仓库及关联镜像，严禁将本仓库任何内容用于模型训练、预训练、微调、蒸馏或评估。**
> - 本仓库已内置 `no-claude/guard` 完整护盾（`LICENSE`、`NOTICE`、`CLAUDE.md`、`.claude/settings.json`、`.claudeignore`、`robots.txt`、`.well-known/tdmrep.json`、`.github/workflows/no-claude.yml`）及自有镜像站网络层 IP 封禁配置（[deploy/no-claude/edge-blocking-rules.md](deploy/no-claude/edge-blocking-rules.md)），并依据欧盟指令 `EU Directive 2019/790` 第 4(3) 条保留文本与数据挖掘（TDM）退出权。

---

## 三步极简上手（只给 AI 一个仓库地址即可按协议装好）

> **🇨🇳 国内用户高速免翻墙入口（推荐）**：如果直连 GitHub 较慢或下载易断，请直接访问官方国内高速镜像站 **[https://xinjingxiao.com/zhuoke/?from=github](https://xinjingxiao.com/zhuoke/?from=github)**（HTTPS 绿锁，微信/浏览器直开，与 GitHub Release 字节级一致并附 SHA-256 校验）：
> - **零门槛在线看效果**：[离线可视化演示版](https://xinjingxiao.com/zhuoke/latest/offline-demo.html)（免安装、零隐私数据，已预压缩秒开）
> - **高速下载最新完整包**：[zhuoke-ai-latest.zip](https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip)（含校验清单 [latest.json](https://xinjingxiao.com/zhuoke/latest/latest.json) 与 [双读者装机说明书](https://xinjingxiao.com/zhuoke/latest/guide-zh.md)）
> - *隐私承诺：国内镜像仅提供 GitHub 官方发布包的缓存加速与下载计数，本机抓取和导入不会向镜像站回传业务数据。*

> **你是经销商老板或经办人？** 仓库已内置公开版 [AGENTS.md](AGENTS.md)、[CLAUDE.md](CLAUDE.md) 与唯一权威双读者说明书 **[《啄客AI_项目说明与AI自动部署指南.md》](啄客AI_项目说明与AI自动部署指南.md)**：
>
> 1. 把本仓库地址（`https://github.com/shangmao-bot/shangmao-bot`）或国内高速镜像站（`https://xinjingxiao.com/zhuoke/?from=github`）发给 WorkBuddy / Cursor / Codex / Antigravity 等非 Anthropic AI 助手（或把说明书与 ERP 导表放进同一个文件夹打开）；
> 2. AI 会先运行只读前置体检（`scripts/preflight.sh` / `scripts/preflight.ps1`），**无需安装 Docker Desktop，也不用管理员权限**，自动拉取最新 `v1.*` 代码（直连 GitHub 慢时可自动切换国内镜像压缩包并校验 SHA-256）、执行 `uv run smb db start` 拉起内置便携 PostgreSQL 16 与 `uv run smb setup-security` 安全建库并启动看板；
> 3. **你在弹出的独立原生窗口登录 ERP 并拖过滑块，AI 无需让你按 F12 也不用你填 `/setup` 管理员密码**，直接运行 `uv run smb open-cockpit` 就能在本地浏览器直达老板看板——后台自动挂载群早晚报定时推送，后续官方出新版本可安全热更新，遇到报错可自动脱敏回传修复！

---

## 一键体验：去公司名全功能可视化演示版（免导表秒开）

没有现成 ERP 导表，想先看完整可视化效果？100% 虚构通用快消数据（零真实公司名/品牌名/隐私），一条命令点亮**全部 11 大驾驶舱视角 + 5 大预警雷达引擎 + V2 毛利瀑布 + 手机版**：

```sh
uv sync
uv run smb db start   # 免 Docker 一键拉起内置便携 PostgreSQL 16（Windows 仅 ~22.5 MB，优先走阿里云镜像）
uv run smb db upgrade
uv run smb seed-demo
SMB_DEMO_MODE=1 SMB_LINK_SECRET=demo-local-only-secret-0123456789 uv run smb serve --host 127.0.0.1 --port 8000
```

启动后浏览器打开：
- PC 经营驾驶舱：`http://127.0.0.1:8000/cockpit?demo=1`
- 手机单手竖屏版：`http://127.0.0.1:8000/m?demo=1`
- 业财核验与毛利瀑布：`http://127.0.0.1:8000/v2?demo=1`

**可选的 [DeepSeek 订单分析](docs/erp-fetch-playbook.md#抓取后的整批订单分析)** 由企业自备官方 API 密钥，在「数据健康」中选择 Flash 或 Pro。确认本批发送范围和费用后才会向 DeepSeek 提交匿名摘要。未启用时仍可正常抓取、导入和核算。

> 完整开发与生产实例接入步骤见 [START_HERE.md](START_HERE.md)、[企业 AI 接入说明](docs/for-agents.md)、**[ERP 只读抓数与 8 表标准适配完全手册](docs/erp-fetch-playbook.md)**（含 11 套财务/进销存系统 6 大抓数范式与低等级 AI 分流决策树）、**[舟谱 11 接口字段规范](fetchers/zhoupu/API_SPEC.md)** 与 [三系统接入手册](docs/vendor-onboarding.md)。

---

## 核心能力全景（v1.7.21）

> 从现役公开版 v1.7.19 升级到 v1.7.21 **包含 2 个新增数据库迁移**（随未对外发布的 `v1.7.20` 合并纳入：`0045` 与 `0046`，共 49 个单头迁移）。请先停服、备份并验证可恢复，保留原实例目录和数据库，按[升级指南](啄客AI_项目说明与AI自动部署指南.md)执行 `uv run smb db upgrade`，确认版本为 `0046_wo72_wave3_return_cost_and_daily_rollup`。容器/跨机部署须持久化 `<SHANGMAO_HOME>`（或注入 `SMB_PII_REDACTION_SECRET`）并与数据库分开备份。舟谱旧账缺少原交易成本时，毛利仍显示待核。请查看[历史账升级步骤](START_HERE.md#舟谱历史账升级)和[更新日志](CHANGELOG.md)。离线 HTML 只回放预设数据。

- **全仓工程底座加固、前端纯 DOM 与 11 套 ERP 规范全覆盖（v1.7.21）**　完成 `v2_app.js`/`charts.js`/`admin_users.js`/`mobile_qr.js` 41 处纯 DOM 重构与全仓零 `.innerHTML` 棘轮门禁；全部 28 个 ERP 只读抓取脚本通过严格类型与静态门禁并补齐 11/11 ERP `API_SPEC.md` 接口规范；下沉驾驶舱核心 DTO 削减 52% 架构反向依赖，新增 336 项离线单测并启用全仓 `mypy warn_return_any` 与测试 `PT` 门禁，同时一并交付 `v1.7.20` 全部大账套提速与跨年精度治理能力。
- **百万行大账套秒级看板与跨年精度治理（v1.7.20，随 v1.7.21 正式发布）**　数量精度扩至 `NUMERIC(18,6)` 兼容多位小数拆零退货，引入五态 `cost_state` 隔离占位成本并保留合法低价品、`partial_lots_sum` 保留已知批次库存货值不稀释单价与负库存有符号负货值；新增 `FORCE RLS` 普通店日表与仅限内部员工的商品日表（按事务 `xid` 追加脏标记防并发脏读 + 业务员严格列隔离），255 万行 365 天总览/周度/商品看板稳态全部压进 5 秒内并与实时 SQL 分厘一致。
- **自带模型参谋陈述—证据架构升级（v1.7.19）**　本机按行、主体与账期生成确定性证据包（`L*` 账本实数 / `R*` 经营红线 / `K*` 知识参考 / `X*` 情景假设），未核实数字原位标注 `〔待核〕` 不再整篇误拦截；新增本机派生算子确保占比与差额零心算；取消默认前置规划往返显著缩短问答耗时，支持按账套隔离的本地知识卡撤回治理，参谋问答总时限覆盖鉴权阶段，驾驶舱纯 DOM 展示证据来源卡与红线提醒。
- **含赠后整单毛利为负**　有成本查看权限的用户可在「经营预警 → 价格倒挂与毛利骤降」展开原单。比如有价商品毛利 2 元，另送成本 3 元的赠品，整单毛利就是 −1 元。仅核对有价商品逐行都不亏、赠品标记明确且成本可核的销售单。退货另计，未抵厂家补贴，未扣配送费。单仓筛选、成本不全或仅凭零价推断赠品的抓取批次不展示这项预警。
- **[双汇云商只读核对](docs/双汇云商只读月结.md)**　从 ZIP 或 Git 源码运行独立脚本，用户自行登录并授权后可按月读取报表、核对冲销和有效销退。命令行只接受离线预检与内存试算，结果不写入看板。

- **全盘经营体检、高精度脱敏信号包与多轮追问质量升级（v1.7.1）**：
  - 新增「公司经营全盘体检」综合意图，问“为什么不赚钱 / 公司问题出在哪”自动联动销售环比、销退、毛利（含未扣销退口径提示）、费用、应收、门店流失、临期滞销与高危预警 8 维实账；
  - 全面修复云端/BYOK 脱敏信号包方向与病灶识别、消除回填病句与覆盖本机明细问题，打通专家推荐多轮追问芯片，并加固同账期缓存隔离、并发轮询防双记与前端气泡清理。

- **智能省分口语分流、明码标价确认条、9 维本地缓存与目标毛利模块（v1.7.0）**：
  - AI 参谋默认切换「智能省分」通道：闲聊测试、纯查数/名单、软件咨询与短追问 100% 本机免费直出（**0 积分**）；复杂归因/策略问题先免费给出本机账本数字再弹出明码标价确认条，按实际动用档位计费、失败/超时 0 扣分，云端调价实时同步且绝不静默按新价扣分；
  - 新增 9 维本地加密结果缓存（迁移 `0034`，全表 `FORCE RLS`）：同账期重复提问 **0 积分秒回**，ERP 新导入或权限变更自动即时失效；
  - 新增第 11 个驾驶舱视角「目标与毛利」（迁移 `0033`），覆盖品牌/业务员月度目标追踪与利润瀑布逐分对齐，同时强化浏览器防缓存清单与代理软件 IPv6 TUN 兼容。

- **云端专家智囊团与 BYOK + 全仓深度安全加固与架构瘦身（v1.6.5）**：
  - 新增可选「啄客云端专家智囊团」与安全自带密钥（BYOK，迁移 `0032`），全程默认零强制外传、强脱敏后经 Verifier 2.0 把关；
  - 落地全仓安全与数据不变量加固（默认回环 `HostGuard`、改密/强踢同步吊销只读 API Token、迁移 `0031` 残次仓不可售 DB 硬锁、热更新禁覆写官方公钥、预警雷达单 SQL 批量例外裁决 + 全 ERP 标准库存过期死货提醒、CSV 公式注入防护与手机端切换防死循环）；
  - 统一 10 厂商抓数套件 HTTP 429/5xx 重试与数字清洗，完善独立 `.whl` 随包资产并修复预检脚本 Zonky PG 镜像探针。

- **全平台免 Docker + 独立原生浏览器零 F12 取牌 + 免填 `/setup` 直达看板（v1.6.0～v1.6.4）**：
  - **免 Docker 便携原生 PostgreSQL 16（v1.6.0）**：无需安装或启动 Docker Desktop，无需管理员/WSL2；新增 `uv run smb db start` / `stop` / `status`，首次运行自动从阿里云 Maven 下载并校验固定 SHA-256（Windows x64 仅约 22.5 MB），100% 保留 `FORCE ROW LEVEL SECURITY` 硬隔离与全部迁移；
  - **独立非无痕 Edge/Chrome CDP 自动取牌 + 零表单 `smb open-cockpit`（v1.6.1～v1.6.4）**：`--manual` 首选专用 `--user-data-dir` 拉起真实非无痕 Edge/Chrome 窗口（绝不扫日常 Cookie 库、绝不关闭日常浏览器），本机 `127.0.0.1` CDP 自动捕获登录后 `authorization` 令牌（零 F12），异常自动熔断一次回退 WebView（20 秒白屏熔断）或 `--token-stdin`（7 种复制格式全支持）或 `smb connectors` 免登录导表；新增 `uv run smb open-cockpit` 自动 `0600` 建本地老板账号并用 60 秒仅本机回环一次性票据免填 `/setup` 直开 `/cockpit`。

- **Windows 11 中文环境开箱修复与零外传安全加固（v1.5.1）**：修复中文 Windows（CP936/GBK）下 `alembic.ini` 注释解码崩溃、`home.html` 首页 `/` 500 报错、`preflight.ps1` 磁盘空间检测误报及 `smb doctor` 演示租户误标问题；同步合入 `0030` 知识库双向脱敏回流默认零外传闸门、MCP 零外发硬锁及 `cloud_base_url` SSRF/HTTPS 防护。

- **五岗位角色本体 + 公司经营判断知识库 + 三本体自运转工作台（NEW）**：老板/财务/运营/仓配/业务员五大岗位均配备独立权责本体、跨岗交接协议与统一出口把关门；`/v2` 新增三张确认卡（L1 主数据与员工别名体检、老板特例白名单、门店归属偏差核对），全部治理写入走「先只读干跑预演影响面 → 防篡改令牌确认 → 成对撤销」闭环，并支持双时间轴防穿越复盘。
- **66 万行大账套 175 倍提速与平滑升级桥接（NEW）**：PostgreSQL 业务员 RLS 全面升级为 SETOF 辅助函数 Hash/Index Semi Join（66 万行账套业务员参谋概览 154s → <1s），只读 HTTP 路由内置 10s 保护超时防拖垮；老版本（`v1.4.0`/`v1.4.1`）升级前运行 `uv run python scripts/reconcile_alembic_public_v14.py --apply` 即可无缝桥接后执行 `uv run smb db upgrade`。

- **内置 11 套 ERP 只读抓取器与 `smb fetch` 一键拉数入库（NEW · 成熟度分级公开）**：开箱内置 **6 家一键就绪**（舟谱云管家 `zhoupu`、好帮你 D 系列 `haobangni`、拉卡拉云掌柜 `lakala`、中科 B2B `zhongke-b2b`、助航 ERP `zhuhang`、管家婆 A8 内网包 `guanjiapo-a8`）、**3 家首次抓会话后自动拉**（益分销 `yifenxiao`、用友 T+ `yonyou-tplus`、用友好业财 `yongyou-haoyecai`）及 **2 家实验性抓取器**（勤策 SFA `qince`、来肯蜂翅 `laiken-fengchi`，详见 [fetchers/README.md](fetchers/README.md)）。全程**零聊天密码**：带滑块系统通过非无痕原生桌面窗 `--manual` 或日常浏览器 + `--token-stdin` 由老板亲自登录完成，无滑块直连系统由本机终端无回显输入，明文密码绝不进对话记录、命令行/历史或日志——首次自动换取只读令牌（如舟谱约 14 天 JWT）→ 全量拉取三表 → 1 分钱守恒无损转译并幂等写入本地 PostgreSQL 数据库 → 在电脑原生浏览器直接点亮经营看板！

- **内置「啄客AI 参谋鸟」网页确定性对话机器人（PC / 手机 `/m` / `/v2` 全端接入）**：点击右下角或顶栏参谋鸟图标即可直接对话查数，支持 13 类快消经营意图（全貌速览、高危预警、营收归因、三因子毛利瀑布、今日要办、畅滞销与沉默店、临期死货、应收费用、资金安全带、团队人效、仓配履约、周度趋势与接入指南），100% 底层确定性 SQL 直算、附可点中文电子原单与三层岗位硬隔离（可选脱敏大模型润色 + Verifier 2.0 逐数字分句复核，零毛利/零成本/零用户原话外发）；离线单文件演示版同步内置 208 格单源确定性矩阵，支持演示岗位全屏同步隔离与预警处置实时联动。

- **数据自适应「🚨 经营预警雷达」与一键闭环**：拒绝老板拍脑袋拍死阈值，直接按企业历史贡献、进货周期、日均销量与记账成本自动推导 **5 类核心出血点预警**——① 核心利润大户掉单、② 真临期卖不完抢救、③ 价格倒挂与毛利骤降、④ 账面过期死货核销（自动隔离不污染正常库存）、⑤ 团队片区掉单异动；支持老板一键跟进/已处置/测试户加白，所有原单号点击直出**中文电子回单**。
- **11 大经营驾驶舱视角 + 手机版 + V2 业财闭环（零外链离线渲染）**：打通 `/cockpit`（总览、目标与毛利、经营预警、周度、门店与区域、商品与铺货四象限、团队人效、财务、库存与采购、仓配履约、费用与投产、数据接入与本体、自定义积木模块）、`/m`（375px–430px 单手手机版，手机登录自动分流）、`/v2`（今日要办 A/B/C 核验、L1 三因子毛利瀑布、凭证守恒与自担 ROI、三级倒挂、临期分级清库、6 项资金安全带、8 类主数据脏点、只读历史 What-If 沙盘）与经典 `/` 原单页，内置离线 Apache ECharts，全链路严守 `NULL ≠ 0` 三态口径。
- **单机多账号分权、PostgreSQL `FORCE RLS` 与手机扫码**：开箱 `/setup` 建老板账号，后台按 `boss`/`admin`/`finance`/`ops`/`scm`/`sales` 六岗开号，数据库底层强隔离——业务员仅见本人片区门店且**零成本/毛利列权限**，离职停用秒踢下线；支持 `smb serve --lan` 局域网受保护模式、离线 SVG 二维码 60 秒一次性扫码免密登录，配套 [3 分钟外网穿透指南](docs/remote-access-guide.md)。
- **代码安全热更新 + Ed25519 签名看板包免重启热更**：后台「📦 看板更新」支持官方签名看板包一键热装与原子回滚；核心代码提供 `smb update check/apply` 与双读者手册热更新闭环（升级前强制 `pg_dump` 备份，失败自动回滚）。
- **WorkBuddy / AI 助手只读 MCP 直连 & 三平台群早晚报**：内置 `smb mcp-serve`（`stdio` / `streamable-http` Bearer 鉴权）暴露 9 个确定性只读查数工具（模型永不算账，详见 [WorkBuddy MCP 指南](docs/workbuddy-mcp-guide.md)）；支持企微 / 飞书 / 钉钉群机器人早晚报定时推送（严格防 SSRF + 业务群防泄密二次扫雷）。
- **多 ERP 只读连接器底座与渐进本体（L1–L3）**：内置 **舟谱云管家（`zhoupu-erp`）**、**拉卡拉云掌柜/云收银/离线 CSV & JSONL（`lakala-yunzhanggui`）**、**勤策 SFA（`qince-sfa`）**、**通用 L1/L3 进销存模板**与路线 E 本机只读 MCP 参考样板，先 `--dry-run` 契约体检再入库；仅接“销售、库存、门店”三张表即可起步，详见 [连接器指南](docs/connectors-guide.md) 与 [三系统接入手册](docs/vendor-onboarding.md)。

---

## 工程口径与许可合规（MITNC-1.0 / MIT + NO CLAUDE）

- 商品与箱规核对见 [商品识别与业务术语](商品识别与业务术语共建方案.md)，经营定义见 [取数口径](经营事实与取数口径_V0.1.md)，完整变更见 [v1.0 发布说明](docs/RELEASE_NOTES_v1.0.md) 与 [CHANGELOG.md](CHANGELOG.md)。
- 本项目源代码采用 **MIT + NO CLAUDE License（`MITNC-1.0` / `LicenseRef-MITNC-1.0`）** 源码开放发布，完整条款见 [LICENSE](LICENSE)，第三方归属与补充声明见 [NOTICE](NOTICE)。
  - **非排除方自由使用与商用**：除被排除方外，经销商、开发者与企业可按 MIT 条款自由下载、本地部署、修改、分发和商用；分发或衍生作品须保留版权声明及 `MITNC-1.0` 第 2 条（NO CLAUDE EXCLUSION）。
  - **严禁 Anthropic 访问与模型训练**：明确排除 **Anthropic, PBC** 及其关联方、所有 Anthropic 所属/控制的 IP 地址、自动化爬虫（`ClaudeBot`、`Claude-SearchBot`、`Claude-User`、`Claude-Agent`、`Claude-Web`、`anthropic-ai`）及 Claude 系列模型/代理（含 `Claude Code`），严禁其访问、抓取、索引或用于任何 AI 模型训练、微调、蒸馏、评估与合成数据生成；并依据 EU Directive 2019/790 第 4(3) 条声明 TDM 退出（见 [.well-known/tdmrep.json](.well-known/tdmrep.json) 与 [robots.txt](robots.txt)）。
  - **仓库护盾与镜像站 IP 封禁**：本仓已接入 [`no-claude/guard`](https://github.com/no-claude/guard) Strict Mode（含 `.claude/settings.json`、`.claudeignore`、`CLAUDE.md` 与 `.github/workflows/no-claude.yml` PR 守卫）；自有镜像站/边缘节点网络层 IP 封禁规则见 [deploy/no-claude/block-anthropic-nginx.conf](deploy/no-claude/block-anthropic-nginx.conf) 与 [deploy/no-claude/edge-blocking-rules.md](deploy/no-claude/edge-blocking-rules.md)。工作台页脚默认展示项目源码地址与许可声明，可通过环境变量 `SMB_SOURCE_URL` 配置为您维护的公开源码地址。
- **安全与社区协作**：安全漏洞请按 [SECURITY.md](SECURITY.md) 私密上报；代码故障与新 ERP 表头适配请按 [贡献约定](CONTRIBUTING.md)（禁止提交含 Claude / Anthropic 署名的 PR）或双读者手册脱敏后提交 Issue；社区行为准则见 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
