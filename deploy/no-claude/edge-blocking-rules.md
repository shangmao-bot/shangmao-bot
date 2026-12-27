# 网络层与边缘 WAF 封禁 Anthropic 所有 IP 地址与爬虫指南

本仓库源代码采用 **`MIT + NO CLAUDE License (MITNC-1.0)`**，并已接入 **`no-claude/guard`** 仓库护盾。

> **重要技术边界说明**：GitHub.com 公开仓库不支持仓库所有者按 IP 段在平台层拦截请求；GitHub 仓库内通过 `LICENSE`（MITNC-1.0）、`NOTICE`、`CLAUDE.md`、`.claude/settings.json`、`.claudeignore`、`robots.txt`、`.well-known/tdmrep.json` 与 `.github/workflows/no-claude.yml` 实现法律声明、机器退出（EU TDM Opt-out）及 CI/Agent 拦截。**网络层真实 IP 封禁**请部署在自有镜像站与文档服务器（例如 `xinjingxiao.com/zhuoke/`）。

- Anthropic 官方爬虫 IP 注册表：`https://claude.com/crawling/bots.json`
- 官方 IP 架构文档：`https://platform.claude.com/docs/en/api/ip-addresses`
- 社区 IP 同步仓库：`https://github.com/xaronnn/anthropic-ip-blocklist`

---

## 1. 一键同步 Anthropic 最新官方 IP 段（推荐定时任务）

使用 `no-claude/guard` 内置 `sync-ips` 命令实时拉取并生成对应防火墙规则：

```bash
# Nginx 片段配置（请在对应 server {} 或 location {} 内使用 `include /etc/nginx/snippets/block-anthropic-ips.conf;`，勿直接放进顶层 http {} 的 conf.d/）
npx no-anthropic sync-ips --format nginx --out /etc/nginx/snippets/block-anthropic-ips.conf && nginx -t && nginx -s reload

# Cloudflare WAF 表达式
npx no-anthropic sync-ips --format cloudflare

# Caddy / Apache / iptables
npx no-anthropic sync-ips --format caddy
npx no-anthropic sync-ips --format apache
npx no-anthropic sync-ips --format iptables
```

已随仓内置最新快照模板：[block-anthropic-nginx.conf](block-anthropic-nginx.conf)（同步自 `https://claude.com/crawling/bots.json`，快照时间 `2026-12-19T23:26:35Z`）。

---

## 2. Cloudflare WAF 自定义拦截规则

进入 **Security -> WAF -> Custom rules -> Create rule -> Edit expression**，设置 **Action = Block**：

```txt
(ip.src in {216.73.216.0/22 153.61.208.192/27 34.152.124.140/32 34.153.21.190/32 34.162.27.34/32 34.162.86.102/32 34.162.90.102/32 34.162.111.78/32 34.162.153.71/32 34.162.191.81/32 34.162.230.222/32 34.162.244.71/32 34.186.252.4/32 136.79.143.251/32 136.83.20.215/32}) or (lower(http.user_agent) contains "claudebot") or (lower(http.user_agent) contains "claude-searchbot") or (lower(http.user_agent) contains "claude-user") or (lower(http.user_agent) contains "claude-web") or (lower(http.user_agent) contains "anthropic-ai")
```

---

## 3. 自有镜像站（`xinjingxiao.com/zhuoke/`）配套静态声明

请同步将本仓库根目录的以下两个文件托管至自有站点根路径：
- `https://<your-domain>/robots.txt`（屏蔽 `ClaudeBot`、`Claude-SearchBot`、`Claude-User`、`Claude-Web`、`anthropic-ai`）
- `https://<your-domain>/.well-known/tdmrep.json`（欧盟 TDM 机读退出权 `tdm-reservation: 1`）
