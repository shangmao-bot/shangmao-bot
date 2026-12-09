# 手机局域网与外网扫码访问指南（3 分钟安全配置）

本手册面向自装「啄客AI」的经销企业老板与管理员，介绍如何安全地让公司同事在**公司 Wi-Fi 局域网内**或**外出拜访门店时通过手机外网**扫码查看各自岗位的经营看板。

> **安全铁律（必读）**
> 1. **严禁直接把本机 HTTP `8000` 端口通过路由器端口映射到公网！** 明文 HTTP 在公网传输存在密码窃听与中间人劫持风险。
> 2. 只要开启局域网或外网访问，必须先设置**高强度数据库口令**和**随机签名密钥 `SMB_LINK_SECRET`**，并让每个员工使用**独立岗位账号**登录（业务员在数据库层硬隔离，看不到商品进价和毛利）。

---

## 方案一：公司同一 Wi-Fi 局域网扫码（零额外软件）

适合老板、财务、运营和在公司内的同事直接用手机看数。

### 第 1 步：设置安全口令与密钥（切局域网前必须完成）

**默认免 Docker 便携库推荐方式（1 条命令全自动完成，无需手改密码）**：

```bash
uv run smb setup-security
```

该命令会自动生成高强度随机数据库口令（同步完成 `ALTER ROLE`）与随机签名密钥 `SMB_LINK_SECRET`，以 `0600` 权限写入本机配置目录 `$SHANGMAO_HOME/runtime.env`（`smb serve` 启动时自动读取）。

**若使用 Docker Compose 手动部署，也可按需在终端手动修改角色口令并注入环境变量**：

```bash
# 1. Docker 部署修改数据库角色口令（仅首次需要）
docker compose exec -T pg psql -U postgres -c "ALTER ROLE smb_app PASSWORD '请替换为至少12位随机应用口令';"
docker compose exec -T pg psql -U postgres -c "ALTER ROLE postgres PASSWORD '请替换为至少12位随机管理口令';"

# 2. 设置本次启动所需的环境变量（不要写入 Git 仓库）
export SMB_PG_APP_PASSWORD='请替换为至少12位随机应用口令'
export SMB_PG_SUPER_PASSWORD='请替换为至少12位随机管理口令'
export SMB_LINK_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
```

### 第 2 步：以受保护局域网模式启动

```bash
uv run smb serve --lan --port 8000
```

启动成功后，终端会自动检查三道安全闸门（非默认库口令、≥32 字节签名密钥、非演示混库），并自动开启 Host 白名单防 DNS Rebinding，随后直接打印类似下面的局域网地址：

```text
局域网访问 http://192.168.1.25:8000/login
手机版入口 http://192.168.1.25:8000/m
```

### 第 3 步：电脑上点「📱 手机扫码」直接扫

1. 在电脑浏览器打开驾驶舱 `/cockpit` 并用员工账号登录；
2. 点击右上角 **「📱 手机扫码」**；
3. 切到 **「局域网扫码」**，用微信或手机相机扫码即可打开手机版登录页；
4. 如果想**免输密码直接登录自己手机**，可点 **「生成 60 秒一次性扫码授权码」**，扫码点确认即可秒进 `/m`（60 秒后或扫完一次自动作废，后台完整留审计日志）。

---

## 方案二：外出手机也能看 —— 3 分钟免费 Cloudflare Tunnel（推荐）

无需公网 IP、无需路由器改配置、无需买云服务器，全程自动 **HTTPS 加密**，手机在 4G/5G 外网随时安全扫码。

### 第 1 步：安装 `cloudflared`

- **macOS**：`brew install cloudflared`
- **Windows**：`winget install --id Cloudflare.cloudflared`
- **Linux（Debian/Ubuntu）**：参照 Cloudflare 官方包源安装 `cloudflared`。

### 第 2 步：一键拉起免费 HTTPS 隧道

- **快速体验（无需域名，30 秒出随机 `https://*.trycloudflare.com` 临时地址）**：
  ```bash
  cloudflared tunnel --url http://127.0.0.1:8000
  ```
- **正式固定使用（绑定自己域名的免费 Cloudflare Zero Trust Tunnel）**：
  1. 在 Cloudflare Zero Trust 控制台创建 Tunnel，将公网域名（例如 `https://bot.yourcompany.com`）指向本机 `http://127.0.0.1:8000`；
  2. 按控制台提示在本机注册并启动 `cloudflared` 服务。

### 第 3 步：在啄客AI后台填入外网 HTTPS 地址并自检

1. 建议启动啄客AI时声明可信本机反代网段，使防爆破限流准确识别真实手机 IP，并让浏览器 Cookie 自动附加 `Secure` 属性：
   ```bash
   export SMB_TRUSTED_PROXY_CIDRS="127.0.0.1/32,::1/128"
   export SMB_PUBLIC_BASE_URL="https://bot.yourcompany.com"
   uv run smb serve --lan --port 8000
   ```
2. 也可以直接用老板/管理员账号打开 `/cockpit` → 点击 **「👥 账号与权限」** → 切到 **「外网与扫码设置」**；
3. 填入 `https://bot.yourcompany.com` 并保存，点击 **「检测 HTTPS 连通性」**；
4. 检测通过后，点击顶部 **「📱 手机扫码」→「外网手机扫码」**，即可生成外网 HTTPS 移动端二维码和 60 秒免输密扫码授权码。

---

## 方案三：其他可选安全穿透方案

| 方案 | 适用场景 | 关键配置要点 |
|---|---|---|
| **Tailscale** | 老板与核心高管少数几台手机内部直连，不对外暴露公网域名 | 电脑与手机装 Tailscale 同账号组网，启用 Tailscale Serve HTTPS 或直接通过 `100.x.y.z:8000` 局域网段访问（`smb serve --lan` 已自动放行 `100.64.0.0/10`） |
| **自有服务器 Nginx + frp HTTPS** | 企业已有云主机与备案域名 | 在云主机 Nginx 终止 TLS 1.2/1.3，转发 `Host`、`X-Forwarded-Proto: https`、`X-Forwarded-For` 到内网 frp 通道，并在啄客AI配置 `SMB_TRUSTED_PROXY_CIDRS` 与 `SMB_ALLOWED_HOSTS` |

---

## 常见问题排查

- **扫码提示「Host 不在允许白名单内」**：请将您的外网域名填入后台「外网与扫码设置」，或在环境变量 `SMB_ALLOWED_HOSTS` 中追加该域名（逗号分隔）。
- **手机扫码授权码提示已失效**：授权码默认 60 秒有效且仅限单次核销；如果担心发错人，可在电脑端点击「立即撤销」秒级作废。
- **员工离职如何立刻断开其手机访问**：在 `/cockpit` →「👥 账号与权限」里点击该员工的 **「停用」**，该员工的电脑与手机会话将在下一次请求时立即失效（HTTP 401）。
