<!-- ZHUOKE_AI_PUBLIC_CLAUDE_ENTRYPOINT -->
# 啄客AI · Claude Code / WorkBuddy / AI 助手快速入口（CLAUDE.md）

本仓库为「啄客AI · 经销商生意洞察管家（新经销旗下AI产品）」开源发布版。

请直接遵循以下三步执行：
1. **先读唯一权威执行协议**：[啄客AI_项目说明与AI自动部署指南.md](啄客AI_项目说明与AI自动部署指南.md)（同时参考 [AGENTS.md](AGENTS.md)）。
2. **先跑零依赖只读体检**：
   - macOS / Linux：`bash scripts/preflight.sh`
   - Windows：`powershell -ExecutionPolicy Bypass -File scripts/preflight.ps1`
3. **严守安全红线**：不在仓库目录写 `.env`（统一用 `uv run smb setup-security` 写入 `0600` 实例 `runtime.env`）；绝不向老板索要明文密码（建号必须在部署本机 `127.0.0.1` 打开 `/setup`）；严禁模型自行算账；故障反馈前必须跑通 `scripts/check_public_surface.py`。
