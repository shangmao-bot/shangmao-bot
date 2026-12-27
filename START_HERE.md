# 从这里开始：让 AI 为这家经销商搭建「啄客AI」工作台

> **第一次上手请优先阅读双读者总说明书**：[啄客AI_项目说明与AI自动部署指南.md](啄客AI_项目说明与AI自动部署指南.md)（前半段给老板看，后半段直接交给 AI 执行拉取代码、建号、热更新与脱敏故障回传）。

把啄客AI项目文件夹设为 AI 的工作目录。可以对 AI 说：

> 请读这个项目。我们用【系统名称】管理【业务】，我最想看清【一个经营问题】。请找出仓库里可以复用的部分，接入我们授权的数据，为我们搭建一个能刷新、能追原单的本地工作台。字段或商品含义拿不准时，告诉我要核哪张单。

## 给接手项目的 AI

> **能力边界与防卡死铁律（先读后干）**
> - **终极目标**：在老板本机把真实授权的 ERP 经营数据安全、只读、准确地拉进本地 PostgreSQL，并在**电脑系统原生浏览器**中点亮可追原单的本地看板（以老板看到真实生意数字且敢用为唯一终点）。
> - **优先手段**：优先复用仓库现成的 `smb setup-security`、`smb db start`（免 Docker，绝不碰 `wsl.exe`）与 `smb fetch`（10 套只读抓取器：带滑块系统首选非无痕桌面窗 `--manual` 由老板亲登，遇 `WEBVIEW_BLANK_SCREEN`/白屏/风控**立刻单次熔断**改用电脑原生正常浏览器 + `--token-stdin`（已支持 `Copy as cURL`、`copy(document.cookie)` 等 7 种格式），或直接走 `smb connectors` 导表入库；无滑块直连系统在本地终端无回显输入）。
> - **六条安全与防卡死红线（绝不可触碰）**：① 只读不写生产 ERP（严格引入 `readonly_guard.py` 并先跑 `--dry-run`）；② **100% 零对话密码**（明文密码绝不进聊天框、命令行、`echo` 历史或日志，严禁偷读无关目录或扫描浏览器 Cookie 库）；③ **严禁使用无痕/隐私浏览器或 WorkBuddy 等 AI 内置浏览器过滑块**，`v1.6.4` 起 `--manual` 默认拉起**独立非无痕 Edge/Chrome 窗口 + 本机 CDP 自动取牌（零 F12）**；④ 严禁在 Windows 用 COM 置顶（禁 `New-Object -ComObject`）、严禁跑临时 ConPTY 探测脚本，也不只在 AI 内置预览面板打开 `/setup`/`/cockpit`（单机默认 `uv run smb open-cockpit` 免填 `/setup`）；⑤ 严禁大模型算账或对缺失数据补零（`NULL ≠ 0`）；⑥ 五级状态诚实汇报，升级前先停旧 `smb serve` 后台进程。

1. **先了解这家企业。** 从用户的话中提取角色、经营问题和可用来源，缺什么再问什么。把问题落成一个可以验收的页面，例如“按线路看本周实发、退货和净发，并能打开原单”。
2. **看仓库已有哪些能力。** 阅读[企业 AI 接入与贡献说明](docs/for-agents.md)、**[ERP 只读抓数与 8 表标准适配完全手册](docs/erp-fetch-playbook.md)**（汇总 10 套财务/进销存系统 6 大抓数范式与低等级 AI 分流决策树）、**[舟谱 11 接口字段规范](fetchers/zhoupu/API_SPEC.md)**、[经营事实与取数口径](经营事实与取数口径_V0.1.md)和[商品识别与业务术语](商品识别与业务术语共建方案.md)。对照[标准包](src/shangmao/ingest/standard_package.py)与[查询注册表](src/shangmao/semantic/registry.py)，列明可以直接复用的入口和本次缺少的一段。
3. **从一个现有来源接一笔业务。** 先对照已有连接器的样例，用这家公司的列名填写映射，导入一张合成或脱敏样单。逐项对照原单号、商品、单位和金额。例如碰到“出库金额”，金额性质须以来源说明或经办人核对为准。样单对上后再刷新下一批。若现有连接器不支持该来源，指出缺哪种接口、哪份规格或哪个字段，作为单独的适配任务。企业凭据由管理员在本机配置，原始记录由本地程序处理。
4. **把工作台做出来。** 按岗位选择页面、筛选维度和指标，调用受限查询。交给用户本机入口、已接的数据范围、实际可用的页面，以及一条能从数字追到原单的分析。只要展示演示数据，就在页面清楚标注。接入新一批数据后，用同一个本地配置再刷新一次。

## Windows 单机安装与启动（含 WorkBuddy）

从源码根目录打开 Windows PowerShell 5.1。每次用独立的 `powershell -NoProfile` 子进程运行，脚本只清理该进程继承的 Python 路径和旧库连接。前两行可在 WorkBuddy 内执行。安装正常结束后，另开 Windows 桌面 PowerShell，进入同一源码目录运行第三行。下例假设建议的数据库端口和网页端口分别为 5433、8000，若已占用，请按体检结果替换。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\preflight.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows-local.ps1 -Action Install -PgPort 5433
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows-local.ps1 -Action Start -WebPort 8000
```

- 首次安装会同步锁定依赖、初始化本机 PostgreSQL、核对迁移头、体检并验证连接器，正常停库后自动在桌面生成带啄客 Logo 的本地看板快捷方式（纯文本 `.url` + `.ico`，零 COM，不想要可加 `-NoShortcut`）。旧实例请先备份并按升级指南处理。日常只在独立的桌面终端运行 `Start`，避免任务宿主退出时回收进程。脚本会启动数据库并另开看板窗口，等 `/readyz` 就绪后同步更新桌面快捷方式并在原生浏览器打开看板。新版内置数据库会脱离启动终端。命令成功返回后可以关闭启动终端，请保留新开的看板服务窗口。若数据库由旧版本启动，需先正常停库再用新版启动，已运行的进程不会自动切换。
- 单机默认目录为 `$HOME\.shangmao`。第二个实例的每条 `windows-local.ps1` 命令都加同一 `-ConfigDir "$HOME\ZK-Test"`，另选空闲数据库端口和网页端口。脚本的实例选择只在该进程生效。另开终端导入、查账或停库时，仍需使用同一实例，例如 `uv run smb --config-dir "$HOME\ZK-Test" db status --json`。若仅做离线回放，启动时加 `-Offline`，关闭云端参谋外发和定时推送。加 `-NoOpen` 可只验就绪，不建号、不开网页。
- WorkBuddy 超时后先确认原命令已经结束，再用下方 `Status` 检查。仅在首次安装已建库、尚未完成初始化时，用 `powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows-local.ps1 -Action Resume` 续装，仍指定原来的实例目录。它会复用配置和端口，验证数据库连接后继续迁移和自检。安装结束后按上述步骤启动。若已有实例的数据库退出，请核查数据库日志，在对应看板窗口按 Ctrl+C，再到桌面 PowerShell 运行 `Start`。若只有网页端口占用，先确认监听程序。若提示迁移不一致，核对目录和备份，再对该实例执行 `smb db upgrade`。请勿删除数据库文件。
- 需要停机时先在对应看板窗口按 **Ctrl+C**，等网页端口释放后执行 `Stop`。脚本保留数据，不注册自启动。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows-local.ps1 -Action Status -WebPort 8000
# 确认需要停库，并已在看板窗口按 Ctrl+C 后执行
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows-local.ps1 -Action Stop -WebPort 8000
```

## 舟谱历史账升级

先备份原库和标准包。新版查询会把缺少本次取证规则的旧舟谱标准包成本列为待核，即使库中已存有正数。原销售、退款及原成本值保留。已核毛利可能减少或暂不显示。库存估值使用的商品档案进价不能证明历史销售成本。

在本机执行以下命令。替换目录和租户名，清单放到标准包以外的个人目录，每次用新文件名。

```powershell
uv run smb fetch import-bundle zhoupu --tenant default --dir "标准包目录" --dry-run --evidence-out "$HOME\舟谱补证清单.json" --json
```

- 退出码 2 且清单中 `reason` 为 `line_conflict` 时，整包拒收。`conflicts` 按明细表及原因分组。`groups` 内的数字从 `sales.csv` 第一条有效数据记录起算，表头不计。仅对同一份标准包有效，请保留原始排列。核对来源单据，确属拆行请取得真实 `lineNo`，重复导出请在来源端确认后重新出包。保留前导零，不要手填顺序号或自行删行。若为 `invalid_bundle`，先核对标准包格式和导出契约。
- 退出码 0 表示预检通过。再看 `pending_cost_rows` 和 `cost_evidence`。销售行核对交易总成本 `financeCostAmount` 或基本单位成本 `baseCostPrice`，同时取得 `financeSalesBaseQuantity` 与 `baseUnitName`。两种成本都有时必须一致。只改标记、用档案价补单价或由利润倒算均不能补证。详见[舟谱来源字段](fetchers/zhoupu/API_SPEC.md#标准包核对规则)。
- `return_references` 只统计引用是否提供。独立退货另核对原销售单号与原销售行号。只有原销售行可唯一关联且交易成本已核时才冲回成本。缺原单凭据的退款仍计入净销售额。
- 预检不写库，清单不能用于签收。取得补证包后，另建空库，逐项核对单数、销售行、退款、净销、已核成本和待核行，再决定是否切换。原包复导不会补出凭据，新包不能覆盖旧批次同号单。费用抓取失败、缺核销记录另行核实。

## 先在本机跑通一张合成销售原单

在仓库根目录打开终端，使用 Python 3.11 或更新版本。每行单独执行（三选一完成本机数据库准备）：

### 路径 A：免 Docker 内置便携 PostgreSQL 16（默认推荐，零管理员权限）

```sh
uv sync   # 国内慢时可先设 UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple；离线可加 --offline --no-build-isolation
uv run smb setup-security --skip-db-alter
uv run smb db start   # 首次自动从阿里云下载官方便携 PG16 并校验 SHA-256，仅监听 127.0.0.1
uv run smb setup-security
uv run smb db upgrade   # 跨任意工作目录自动定位迁移脚本（等价于仓库根目录执行 uv run alembic upgrade head）
```

> 同机启动第二套隔离实例时，指定独立 `--config-dir`（或 `SHANGMAO_HOME`）与空闲 `--pg-port`（如 `5434`）即可互不冲突：`uv run smb --config-dir ~/.smb-2 setup-security --pg-port 5434 --skip-db-alter && uv run smb --config-dir ~/.smb-2 db start --pg-port 5434`。

### 路径 B：Docker Compose 或复用已有本机 PostgreSQL（可选高级方案）

若已有 Docker 环境，可执行 `docker compose up -d --wait && uv run smb db upgrade`。若本机已运行 PostgreSQL 16+（有无 `pgvector` 均可，内置 `pg_trgm` 即可）：

```sql
CREATE EXTENSION IF NOT EXISTS pg_trgm;
-- 可选：若服务端已装 pgvector 再执行 CREATE EXTENSION IF NOT EXISTS vector;
```

接着导入应用角色定义（[10_roles.sql](deploy/pg-init/10_roles.sql)）再执行迁移：

```sh
psql -d <你的库名> -f deploy/pg-init/10_roles.sql
SMB_PG_HOST=127.0.0.1 SMB_PG_PORT=<端口> SMB_DB_NAME=<库名> uv run smb db upgrade
```

### 路径 C：一键安全初始化、启动工作台并开箱建号（V2.1 多账号 + 局域网/外网扫码 + 定时群推送）

```sh
# 0) 首次装机推荐先跑零依赖只读环境体检：
#    macOS/Linux: bash scripts/preflight.sh
#    Windows:     powershell -ExecutionPolicy Bypass -File scripts/preflight.ps1
export SHANGMAO_HOME="$HOME/.shangmao"
uv run smb init
# 一键生成高强度随机数据库口令 + SMB_LINK_SECRET，同步执行 ALTER ROLE 并以 0600 落盘至 $SHANGMAO_HOME/runtime.env：
uv run smb setup-security
uv run smb doctor

# 1) 快速体验只读演示数据（默认仅本机回环访问，不触发群早晚报推送）：
uv run smb seed-demo
SMB_DEMO_MODE=1 uv run smb serve --port 8000

# 2) 企业正式单机/局域网运行（自动读取 $SHANGMAO_HOME/runtime.env，自动挂载群早晚报定时调度器）：
uv run smb serve --lan --port 8000
```

在浏览器可按需打开全套零外链本地工作台（已打通统一顶栏导航，单机默认运行 `uv run smb open-cockpit --port 8000` 免填 `/setup` 直达 `/cockpit`，登录后电脑默认直达 `/cockpit`、手机自动进 `/m`，手机直接访问 `/` 亦自动跳转 `/m`，需要多账号时亦可从 `/setup` 建号）：
- `uv run smb open-cockpit --port 8000` — 一键免填 `/setup` 自动创建 `0600` 本机老板账号、在桌面自动生成带啄客 Logo 的本地联网看板快捷方式（可通过 `--no-shortcut` 跳过，也可单独运行 `uv run smb create-shortcut --port 8000` 随时重建或改配局域网地址），并通过 60 秒仅本机回环一次性票据在系统原生浏览器直达 `/cockpit`
- `http://127.0.0.1:8000/setup` — 可选：手动开箱初始化首位老板/管理员账号（`boss`/`admin`），随后在驾驶舱右上角「👥 账号与权限」中为财务/运营/供应链/业务员开号分权、配置企微/飞书/钉钉群早晚报
- `http://127.0.0.1:8000/login` — 员工账号登录页（支持防爆破锁定与安全会话 Cookie）
- `http://127.0.0.1:8000/cockpit?demo=1` — PC 11 大视角经营驾驶舱（离线 ECharts 6.1.0、内置「啄客AI 参谋」参谋鸟对话机器人、积木/AI 自定义模块、「看板更新」免重启签名热更新、「AI工作台」只读密钥、「手机扫码」60 秒免密授权）
- `http://127.0.0.1:8000/m`（或 `/cockpit/m`） — 单手竖屏移动端经营驾驶舱
- `http://127.0.0.1:8000/v2` — V2.0 决策与核验工作台（今日要办 A/B/C 结案、L1 毛利瀑布、业财核验、资金安全带与主数据体检、历史只读 What-If 沙盘）
- `http://127.0.0.1:8000/` — 经典原单与商贸本体工作台（支持单次签名 `/d` 原单明细下钻）

常用 V2.1 运维与生态接入命令：
- **WorkBuddy / Cursor / Codex 只读直连**：在驾驶舱点「AI工作台」生成个人只读密钥，复制 3 行配置运行 `smb mcp-serve --transport stdio`（或 `--transport streamable-http --port 8100`），详见 [WorkBuddy 只读 MCP 直连指南](docs/workbuddy-mcp-guide.md)。
- **外网手机 5G 扫码访问**：支持 Cloudflare Tunnel / Tailscale / Nginx HTTPS，详见 [3 分钟免费外网穿透指南](docs/remote-access-guide.md)。
- **核心版本安全检测与升级**：`uv run smb update check` / `uv run smb update apply`（升级前自动 `pg_dump` 备份数据库并校验 Ed25519 签名与哈希）。
- **命令行账号运维兜底**：`uv run smb users list / create / reset-password / disable / create-token`。

用 Ctrl+C 停止本机服务。

## 一键 ERP 自动抓取（内置 10 大系统）与连接器/本体工作流

- **首选一键自动抓数入库（内置 10 大 ERP，详见 [fetchers/README.md](fetchers/README.md)）**：
  - 查看全部 10 套内置抓取器（舟谱、拉卡拉、中科 B2B/龙虾、助航、勤策、用友 T+、用友好业财、益分销、来肯蜂翅、管家婆 A8）：`uv run smb fetch list`
  - 一键登录换令牌 + 拉数 + 自动无损入库本地 PostgreSQL（以舟谱为例：先通过 `--manual` 拉起独立非无痕浏览器窗口由本人完成登录与滑块，约 14 天有效期内免重登，严禁把明文密码放进命令行或聊天历史）：
    ```sh
    uv run smb fetch login zhoupu --manual
    uv run smb fetch run zhoupu --tenant default --days 90
    ```
- **连接器接入（离线导表兜底：通用及舟谱/勤策/拉卡拉文件适配器 / 路线 E 参考样板）**：`smb connectors list` → `smb connectors validate --all` → `smb connectors configure <连接器> --verify-unit "<核实依据>"` → `smb connectors run <连接器> --tenant <租户> --dir <目录> --dry-run`（详见[三系统经销商接入手册](docs/vendor-onboarding.md)与[连接器底座与自助接入指南](docs/connectors-guide.md)；路线 E 本机演练：`python examples/demo_local_mcp_connector.py --dry-run`）。
0. 一键生成合成试装数据包（可选体验）：`python examples/make_ontology_trial.py /tmp/shangmao-trial` → 检查映射与目录文件：`smb mapping check /tmp/shangmao-trial/mapping.yaml --dir /tmp/shangmao-trial/erp_export`
1. 导入来源表（未确认货号/客户自动行级挂起，不污染已确认指标）：`smb import <数据目录> --tenant <租户> --quarantine-unresolved`
2. 体检当前覆盖度、挂起样本与可启用场景：`smb ontology inspect --tenant <租户>`（启动工作台后管理岗可访问 `/?page=_ontology`）
3. 批量导入企业管理 Excel/CSV（线路、箱规、别名、门店属性、厂家主体）：`smb ontology import <dimensions|packs|aliases|attributes|parties> <表格.xlsx|csv> --tenant <租户>`；随后回放解挂：`smb ontology replay-quarantine --tenant <租户>`
4. 规则级跨源关系确认：`smb ontology discover --tenant <租户>`（含挂起明细样本与 `suggested_rule_id`）→ `preview-rule` 抽样预览 → `confirm-rule <rule_spec> --evidence <业务依据> --tenant <租户>` 批量确认 → 例外逐条 `confirm` / `reject` → `lint` 一致性巡检
5. 按阶段启用预置经营场景与变动归因：`smb ontology scenario enable <模板ID> --tenant <租户>`、`smb ontology attribute --tenant <租户> --current 2026-10-01:2026-11-01 --baseline 2026-09-01:2026-10-01`
6. **V2.0 行业分析与体检工具链（`smb v2`）**：支持 `compile-config` / `explain-config`（配置编译与说明）、`check-dirty`（8 类主数据脏点）、`safety-floor`（6 项资金安全带）、`today-actions`（岗位今日要办）、`waterfall`（L1 三因子毛利瀑布）、`expiry-clearance`（临期分级清库）、`whatif-sandbox`（只读历史沙盘）与 `shadow-report`（影子运行五门禁，详见[V2.0 发布说明](docs/RELEASE_NOTES_v2.0.md)）。

接入自己的账套、设置本机登录或复验两种来源，见[本机接入手册](docs/local-workbench.md)与[进场安装问卷](docs/进场安装问卷_WorkBuddy自动校正版.md)。代码采用 [MITNC-1.0（MIT + NO CLAUDE）](LICENSE)（严禁 Anthropic 所有 IP 地址访问与模型训练）。独立试装验收题见[试装记录](docs/independent-trial.md)。
