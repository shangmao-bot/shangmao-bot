<!-- ZHUOKE_AI_PUBLIC_AGENTS_ENTRYPOINT -->
# 啄客AI（商贸Bot）· 面向用户侧 AI 助手的执行入口（AGENTS.md）

欢迎接手「啄客AI · 经销商生意洞察管家（新经销旗下AI产品）」开源仓库。

## 唯一权威装机与运维手册

- 请**优先完整阅读**仓库根目录的 **[《啄客AI_项目说明与AI自动部署指南.md》](啄客AI_项目说明与AI自动部署指南.md)**，严格按「第二部分：跨平台 AI 自动执行协议」逐步落地。
- 接入舟谱 / 勤策 / 拉卡拉或通用导表时，继续阅读 [docs/vendor-onboarding.md](docs/vendor-onboarding.md) 与 [docs/进场安装问卷_WorkBuddy自动校正版.md](docs/进场安装问卷_WorkBuddy自动校正版.md)。
- 接入 WorkBuddy / Claude / Cursor 只读查数 MCP 时，阅读 [docs/workbuddy-mcp-guide.md](docs/workbuddy-mcp-guide.md)。

## 版本与环境起步四条铁律

1. **版本通道与国内镜像加速**：检出最新稳定发布 Tag 时请筛选 **`v1.*`**（例如 `git tag -l "v1.*" --sort=-v:refname`），不要误切历史 `v2.1.*` 开发标签。若用户所在网络直连 GitHub 较慢或超时，优先从官方国内高速镜像站下载最新稳定包：`https://xinjingxiao.com/zhuoke/latest/zhuoke-ai-latest.zip`，并按 `https://xinjingxiao.com/zhuoke/latest/latest.json` 校验 SHA-256 后解压使用（国内镜像站总入口：`https://xinjingxiao.com/zhuoke/`）。
2. **先体检再动工**：装依赖之前，先运行只读零依赖前置体检脚本：
   - macOS / Linux：`bash scripts/preflight.sh`
   - Windows PowerShell：`powershell -ExecutionPolicy Bypass -File scripts/preflight.ps1`
   拿到 JSON 结果后再向老板确认补装缺件与国内镜像（绝不静默执行安装或改全局配置）。
3. **不在仓库里建 `.env`**：程序遵循安全红线不自动读取仓库内 `.env`。请通过 `uv run smb setup-security` 将随机强口令、签名密钥和端口持久化到受信任实例目录（`$SHANGMAO_HOME/runtime.env` 或 `~/.shangmao/runtime.env`，权限 `0600`），启动时由 CLI 自动按白名单加载。
4. **凭据人机分离 & 生产零接触**：
   - 严禁让老板把管理员密码、ERP 密码或数据库密码发进 AI 聊天窗口；首次建号必须由老板在本机浏览器打开 `http://127.0.0.1:<端口>/setup` 亲手输入；
   - 严禁直连生产 ERP 写库；所有经营数字 100% 由 PostgreSQL 确定性查询引擎核算，缺证老实标「待核」（`NULL ≠ 0`）；
   - 向官方仓库反馈代码 Bug 前，必须运行 `uv run python scripts/check_public_surface.py <脱敏目录>` 确认 `0 项需处理` 并经老板亲眼确认。
