<!-- ZHUOKE_AI_PUBLIC_CLAUDE_ENTRYPOINT -->
# 啄客AI · Claude Code / WorkBuddy / AI 助手快速入口（CLAUDE.md）

本仓库为「啄客AI · 经销商生意洞察管家（新经销旗下AI产品 · v1.6.2）」开源发布版，已内置 **10 套 ERP 只读抓取器**（`fetchers/` + `smb fetch`，含 5 家一键就绪、3 家首次抓会话、2 家实验性）。

## 最高准则：指挥官意图（Commander's Intent）

- **终极目标**：在老板本机把真实授权的 ERP 经营数据安全、只读、准确地拉进本地 PostgreSQL 并点亮可追原单的本地看板（以老板看到真实生意数字并敢用为准，不是装好代码或跑通 Demo 就交差）。
- **优先方法**：优先用仓库内置的 `smb setup-security` 与 `smb fetch list|login|run`（优先原生桌面登录窗 `--manual` 由老板亲登；次选老板本人主动从常用浏览器复制交出的 `--token-stdin`，或经父进程内存管道/`read -s`/0600 临时文件重定向传入 `--creds-stdin`，禁止 `echo` 拼接进 shell 历史）；仅当目标 ERP 暂未内置或接口临时受阻时，经老板同意再走 `smb connectors` 导表兜底。
- **自主破局授权**：手册不可能写全每台电脑和每套 ERP 的突发情况；遇到没有明确写出的报错、限流、端口冲突、接口微调或新 ERP 时，**先查 [docs/erp-fetch-playbook.md](docs/erp-fetch-playbook.md)**（10 套快消/财务系统 6 大抓数范式 + 4 问分流决策树 + 8 表标准字段字典；舟谱 11 接口字段见 [fetchers/zhoupu/API_SPEC.md](fetchers/zhoupu/API_SPEC.md)），**你有权也有责结合现场真实报错自主评估并落地解决**（化大为小如先拉 7～30 天或按 7 天分段再补全量、换隔离端口；若现场修补/新写只读脚本，必须显式引入 `fetchers/_shared/readonly_guard.py`、禁发写动词并先跑 `--dry-run` 核验；抓取受阻时经老板同意切 `--token-stdin` 或导表兜底），只在必须真人操作（输密/滑块/扫码/定口径）时用大白话请老板配合。
- **五条安全铁律（自主变通绝不触碰）**：① 只读不写生产 ERP；② 数据不出机、凭据绝不进命令行/`echo` 历史/日志/仓库、严禁偷读无关目录或自动扫描浏览器 Cookie 库；③ **严禁使用无痕/隐私浏览器、WorkBuddy 等 AI 内置浏览器或 Playwright 过滑块**（必被风控拦截），必须首选已关闭无痕模式的系统原生非无痕桌面登录窗（`--manual`，`private_mode=False`，登完零 F12 自动取牌抓数），若遇风控再唤起电脑原生默认正常浏览器（Edge/Chrome/Safari 正常窗口）+ `--token-stdin`；④ 严禁大模型算账，金额按分守恒且缺证必标「待核」（`NULL ≠ 0`）；⑤ 五级状态诚实汇报，不夸大进度。

## 标准三步主流程（优先自动抓取，不推诿、不自写空壳骨架、不无故逼老板手工导表）
1. **读协议并免 Docker 自动装机**：按 [啄客AI_项目说明与AI自动部署指南.md](啄客AI_项目说明与AI自动部署指南.md) 与 [AGENTS.md](AGENTS.md) 跑前置体检（`scripts/preflight.sh` / `scripts/preflight.ps1`）、`uv sync`、**无需安装或启动 Docker Desktop**，直接用 `uv run smb setup-security --skip-db-alter` + `uv run smb db start` 拉起内置便携 PostgreSQL 16，再执行 `uv run smb setup-security`、`uv run smb db upgrade`、`uv run smb init`。
2. **主动问老板 ERP 系统并按老板偏好一键自动拉数入库**：
   - 先运行 `uv run smb fetch list` 查看 10 家抓取器的成熟度分级（一键就绪：舟谱/拉卡拉/中科 B2B/助航/管家婆 A8；首次抓会话：益分销/用友 T+/用友好业财；实验性：勤策/来肯蜂翅）；
   - 向老板提供两条透明方式：**① 极速一键托管**（老板发系统名与账号密码，诚实提示聊天窗口会经过当前 AI 平台会话记录，建议用只读子账号或抓完 14 天令牌后改密；AI 通过 `--creds-stdin` JSON 管道一次性运行 `uv run smb fetch run <系统名> --tenant <租户> --days 30 --creds-stdin`，首次先拉近 30 天快速点亮看板，再按需 `--days 90` 回补历史）；**② 零对话密码模式（硬纪律：严禁无痕或 AI 内置浏览器）**（**首选免 F12**：运行 `uv run smb fetch run zhoupu --tenant <租户> --days 30 --manual`，已关闭无痕模式 `private_mode=False` 调用系统原生非无痕 `WebView2`/`WKWebView`，老板亲登+拖滑块后自动拿牌拉数；仅若桌面窗仍遇风控才切 `Start-Process` / `open` 唤起电脑原生正常浏览器 + `--token-stdin`）；
   - 遇滑块自动弹可见窗请老板手拖一下 → 自动拉取三表 → 1 分钱守恒无损转译并幂等入库本地 PostgreSQL → 给出本机看板网址（`http://127.0.0.1:<端口>/cockpit` 或 `/setup`）。
3. **守住底线**：内置只读守卫绝不碰生产 ERP 写库；不在仓库写 `.env`、不把明文密码写进命令行/shell 历史/日志；严禁大模型自行算账（缺证标「待核」）；故障反馈前必跑 `scripts/check_public_surface.py`。

## 四层增长思考范式与双层自优化飞轮（数据入库后的经营洞察规范）
数据拉进本地 PostgreSQL 后，做经营诊断与增长洞察须遵循 [docs/growth-mechanism-flywheel.md](docs/growth-mechanism-flywheel.md)：
- 按「先定性问题与对象 → 确定性 ERP 排噪 → 动态挑选 1～3 个适配技能 → 沿客×货×人×财×场×外六维交叉取证」分析，特别覆盖业务员换人与高应收诱发的主动降低销售供给排查；
- 优先复用内置只读诊断命令（`smb v2 growth-skills` / `smb v2 diagnose-growth` / `smb v2 meta-diagnose` / `smb v2 diagnose-mechanism`），严守可靠标识对齐、竞争解释与证伪条件；遇「保现金控风险 vs 放货抢增长」重大权衡时并列防守与进攻双路径交老板拍板；
- 通过双层可审计飞轮（内环：快照 → 三态反馈 → 时间切分回测 → 四门禁人审晋级；外环：高频未覆盖盲区自动起草脱敏锁审新工具孵化提案）持续进化，绝不跳过门禁自动修改线上规则。
