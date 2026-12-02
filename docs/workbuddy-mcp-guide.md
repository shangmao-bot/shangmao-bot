# WorkBuddy / Claude / Cursor 只读 MCP 直连指南

经销商AI参谋内置了标准只读 MCP（Model Context Protocol）服务端（`smb mcp-serve`），让老板、财务、运营、供应链和业务员可以直接在 **WorkBuddy、Claude Desktop、Cursor** 等 AI 工作台里用自然语言问经营数据，同时**严守三道安全与确定性红线**：

1. **模型永不算账**：所有数字 100% 来自经销商AI参谋网页驾驶舱同一套已审计的确定性数据库查询引擎，绝不让大模型自行加减或估算金额。
2. **数据库层分权隔离**：每个人的个人只读密钥严格绑定其账号与岗位（`rls_session(..., read_only=True)`）——业务员问毛利、资金安全带或含成本的热更新看板会被硬拦截；员工离职停用或管理员一键吊销密钥后，下一次提问立刻失效。
3. **绝对只读 + 口径诚实（`NULL ≠ 0`）**：MCP 服务只开放查询工具，禁止任何写入、改账或删改操作；所有返回附带口径披露与缺失待核声明。

---

## 第一步：在驾驶舱生成个人只读密钥（30 秒）

1. 使用您自己的员工账号登录经销商AI参谋（如 `http://127.0.0.1:8000/login`）。
2. 在顶部导航栏或驾驶舱右上角点击 **「🤖 AI工作台」**。
3. 填写备注（如“我的 WorkBuddy”）和有效期（建议 90 天），点击 **「一键生成只读密钥」**。
4. 系统会**仅显示一次** `smb_pat_...` 开头的个人只读密钥，并自动生成可直接粘贴的 3 行 MCP 配置片段。

> **命令行备用签发方式**（适合管理员在终端代签）：
> ```bash
> uv run smb users create-token --tenant default --username boss --label "WorkBuddy" --ttl-days 90
> ```

---

## 第二步：接入 WorkBuddy / Claude Desktop / Cursor

### 方式一：本机零网络直连（`stdio`，最推荐）

如果 AI 工作台和经销商AI参谋装在同一台电脑上，**完全不需要开任何网络端口**，直接把面板里自动生成的配置粘贴进 MCP 配置文件即可：

```json
{
  "mcpServers": {
    "shangmao-bot": {
      "command": "smb",
      "args": ["mcp-serve", "--transport", "stdio"],
      "env": {
        "SMB_API_TOKEN": "smb_pat_在此粘贴您的个人只读密钥"
      }
    }
  }
}
```

> 若您的 `smb` 安装在项目虚拟环境中，可将 `"command"` 改为 `uv`，`"args"` 改为 `["run", "--directory", "/你的项目目录路径", "smb", "mcp-serve", "--transport", "stdio"]`。

### 方式二：局域网 / 外网 HTTPS 远程直连（`streamable-http`）

如果经销商AI参谋部署在公司主机或服务器上，同事在自己电脑的 WorkBuddy 里远程连过来：

1. 在部署经销商AI参谋的主机上启动只读 MCP HTTP 服务：
   ```bash
   # 仅本机/反向代理（如 Cloudflare Tunnel / Nginx HTTPS）转发时：
   uv run smb mcp-serve --transport streamable-http --host 127.0.0.1 --port 8100

   # 局域网直连（自动启用口令强度安全闸门）：
   uv run smb mcp-serve --transport streamable-http --host 0.0.0.0 --port 8100
   ```
2. 在 AI 工作台的 MCP 配置中填入地址与个人 Bearer Token：
   ```json
   {
     "mcpServers": {
       "shangmao-bot": {
         "url": "http://127.0.0.1:8100/mcp",
         "headers": {
           "Authorization": "Bearer smb_pat_在此粘贴您的个人只读密钥"
         }
       }
     }
   }
   ```
   > 外网访问请务必通过 Cloudflare Tunnel / Tailscale / Nginx HTTPS 映射到 `https://...`，切勿把明文 HTTP 端口直接暴露到公网（详见 [docs/remote-access-guide.md](remote-access-guide.md)）。

---

## 第三步：支持的 9 个确定性只读工具

连接成功后，您可以直接用自然语言提问，AI 工作台会自动按需调用以下确定性工具：

| 工具名 | 用途说明 | 岗位权限范围 |
|---|---|---|
| `get_company_overview` | 经营全貌核心 KPI 与环比（净销售、退货、收款、毛利等） | 全岗（业务员仅本人辖区且无成本毛利） |
| `get_weekly_trend` | 周度经营趋势 | 全岗（按岗位 RLS 过滤） |
| `get_gross_margin_waterfall` | L1 三因子毛利瀑布（销量/结构/毛利率变动拆解） | 仅老板 / 财务 / 管理员（其他岗位 403） |
| `get_top_products_and_customers` | 畅滞销商品与门店/线路排行 | 全岗（自动按岗位脱敏与片区隔离） |
| `get_inventory_and_expiry_alerts` | 库存健康与临期分级清库预警 | 职员可见完整预警；业务员仅见非成本可售提醒 |
| `get_safety_floor_and_dirty_check` | 资金安全带 6 项红线与主数据 8 类脏点体检 | 老板 / 管理员 / 财务 / 运营 / 供应链（业务员 403） |
| `get_today_actions` | 本人岗位今日要办与待核验闭环动作 | 全岗（本人岗位视角） |
| `list_and_query_custom_boards` | 列出并查询全部自定义看板与**热更新看板包**数据 | 全岗（自动隐藏无权查看的含成本看板） |
| `get_cockpit_links` | 返回对应 PC 驾驶舱、手机版 `/m` 与 V2 工作台直达链接 | 全岗（仅返回本岗位允许视角） |

---

## 安全管理：离职或密钥泄露怎么处理？

- **个人自助吊销**：在驾驶舱「🤖 AI工作台」→「我的只读密钥」列表中点 **「立即吊销」**。
- **管理员统一吊销**：老板或管理员在「🤖 AI工作台」→「全员密钥审计与吊销」标签页可查看全公司全部活跃密钥并一键吊销。
- **离职自动联动**：在「👥 账号与权限」中停用离职员工或执行 `smb users disable` 时，该员工名下的所有浏览器会话和只读 API 密钥都会**秒级全部作废**。
