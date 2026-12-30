/* 商贸Bot PC 驾驶舱右上角「📱 手机扫码看看板」抽屉与 60 秒一次性扫码授权（V21-WO-06） */
(function (global) {
  "use strict";

  const API = global.SMBAPI;
  const esc = (v) => (API && API.escHtml ? API.escHtml(v) : String(v == null ? "" : v));

  function createMobileQrController() {
    let openDrawerFn = null;
    let qrData = null;
    let activeTab = "lan";
    let issuedTicket = null;
    let countdownTimer = null;

    function stopTimer() {
      if (countdownTimer) {
        clearInterval(countdownTimer);
        countdownTimer = null;
      }
    }

    function setWideDrawer(isWide) {
      const panel = document.querySelector("#ck-drawer .drawer-panel");
      if (panel) panel.classList.toggle("wide", Boolean(isWide));
    }

    function copyText(str, btn) {
      const done = (ok) => {
        if (!btn) return;
        const old = btn.textContent;
        btn.textContent = ok ? "已复制 ✓" : "请手动全选复制";
        setTimeout(() => {
          btn.textContent = old;
        }, 2000);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(str).then(
          () => done(true),
          () => {
            const ta = document.createElement("textarea");
            ta.value = str;
            ta.style.position = "fixed";
            ta.style.left = "-9999px";
            document.body.appendChild(ta);
            ta.select();
            let ok = false;
            try {
              ok = document.execCommand("copy");
            } catch (_e) {
              ok = false;
            }
            document.body.removeChild(ta);
            done(ok);
          },
        );
        return;
      }
      const ta = document.createElement("textarea");
      ta.value = str;
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      let ok = false;
      try {
        ok = document.execCommand("copy");
      } catch (_e) {
        ok = false;
      }
      document.body.removeChild(ta);
      done(ok);
    }

    function renderTicketBox(mode) {
      if (!qrData || !qrData.one_click_qr_supported) {
        return `
          <div class="mb-hint">
            提示：使用员工多账号登录（/login）后，可在此一键生成「60 秒一次性免输密扫码授权码」，手机扫码即进自己账号。
          </div>
        `;
      }
      const matchesMode = issuedTicket && issuedTicket.mode === mode;
      if (!matchesMode) {
        return `
          <div class="mb-card">
            <div class="mb-card-hd">
              <h4 class="mb-sec-hd">可选：60 秒免输密码快捷登录自己手机</h4>
              <button type="button" class="btn-primary" id="qr-btn-issue" data-qr-mode="${esc(mode)}">生成 60 秒一次性授权码</button>
            </div>
            <p class="mb-hint">仅限为当前电脑已登录的本人账号签发；手机扫完一次立即失效，60 秒未扫自动作废，后台全程留审计日志。</p>
          </div>
        `;
      }
      const leftSec = Math.max(
        0,
        Math.ceil((new Date(issuedTicket.expires_at).getTime() - Date.now()) / 1000),
      );
      return `
        <div class="mb-card qr-ticket-card">
          <div class="mb-card-hd">
            <h4 class="mb-sec-hd">60 秒一次性免密扫码授权码</h4>
            <span id="qr-countdown" class="adm-badge ${leftSec > 0 ? "ok" : "off"}">${
              leftSec > 0 ? `剩余 ${leftSec} 秒` : "已过期，请重新生成"
            }</span>
          </div>
          <div class="qr-svg-wrap">${issuedTicket.svg}</div>
          <div class="mb-actions" style="justify-content:center">
            <button type="button" class="btn-mini" id="qr-btn-reissue" data-qr-mode="${esc(mode)}">重新生成</button>
            <button type="button" class="btn-mini adm-danger" id="qr-btn-revoke" data-qr-id="${esc(issuedTicket.qr_id)}">立即撤销</button>
          </div>
        </div>
      `;
    }

    function renderDrawer() {
      if (!openDrawerFn || !qrData) return;
      setWideDrawer(false);
      stopTimer();

      const tabs = `
        <div class="mb-tabs" role="tablist">
          <button type="button" class="mb-tab ${activeTab === "lan" ? "on" : ""}" data-qr-tab="lan">公司 Wi-Fi 扫码（局域网）</button>
          <button type="button" class="mb-tab ${activeTab === "public" ? "on" : ""}" data-qr-tab="public">出门在外手机看（4G/5G）</button>
        </div>
      `;

      const boundPort = String(qrData.bound_port || 8000);
      const lanEnablePrompt =
        `请帮我把本机啄客AI 切换到「公司 Wi-Fi 局域网扫码模式」（使用 smb serve --lan --port ${boundPort} 重启），` +
        "并确认电脑防火墙已放行，让我和同事手机连上公司同一 Wi-Fi 后能直接扫码打开看板。";
      const lanFixPrompt =
        `我手机连了公司 Wi-Fi 但扫局域网二维码还是连不上（端口 ${boundPort}），` +
        "请帮我检查啄客AI 是否以 --lan 启动、确认本机真实局域网 IP 和电脑防火墙放行状态。";
      const publicEnablePrompt =
        `请帮我给本机啄客AI（当前端口 ${boundPort}）开通免费的手机外网安全加密访问通道（不要暴露明文 HTTP 端口），` +
        "把生成的 https:// 专属网址填进后台「外网与扫码设置」并测通，让我出门用手机 4G/5G 也能直接扫码看经营看板。";

      let content = "";
      if (activeTab === "lan") {
        const entries = qrData.lan_entries || [];
        const primary = entries[0];
        const lanEnabled = qrData.lan_enabled !== false;

        if (!lanEnabled) {
          const previewQr = primary
            ? `
              <details class="mb-card" style="margin-top:10px;">
                <summary style="cursor:pointer;font-weight:600;">查看开通后的手动启动命令与内网地址预览（技术人员看）</summary>
                <div style="margin-top:10px;">
                  <p class="mb-hint">终端启动命令：<code>uv run smb serve --lan --port ${esc(boundPort)}</code></p>
                  <p class="mb-hint">提示：以 <code>--lan</code> 重启并刷新本页后，此处将自动生成可用二维码。</p>
                  <div class="qr-url-row">
                    <code>${esc(primary.login_url)}</code>
                    <button type="button" class="btn-mini" data-qr-copy="${esc(primary.login_url)}">复制链接</button>
                  </div>
                </div>
              </details>
            `
            : "";
          content = `
            <div class="mb-card">
              <h4 class="mb-sec-hd">当前仅限这台电脑自己看，手机还扫不进来</h4>
              <div class="mb-banner mb-info" style="margin:8px 0;">
                为了保护数据安全，系统默认只允许本台电脑打开，所以现在拿手机扫码会提示「无法连接」。开通公司 Wi-Fi 模式后，电脑和手机连同一个 Wi-Fi 就能随时扫码看。
              </div>
              <p class="mb-hint" style="margin-bottom:6px;"><strong>最省事 1 步开通（不用懂电脑）：</strong></p>
              <ol class="wb-steps">
                <li>点击下面蓝色按钮，把一句话复制下来；</li>
                <li>直接粘贴发给你的 AI 助手（WorkBuddy / Cursor 等），等它 10 秒钟自动重启好；</li>
                <li>刷新本页面，手机连上公司同一 Wi-Fi 扫二维码就能看！</li>
              </ol>
              <div class="mb-actions" style="margin-top:10px">
                <button type="button" class="btn-primary" data-qr-copy="${esc(lanEnablePrompt)}">一键复制给 AI 助手，10 秒帮我开通</button>
              </div>
            </div>
            ${previewQr}
          `;
        } else {
          const cards = primary
            ? `
              <div class="mb-card qr-card">
                <div class="qr-svg-wrap">${primary.svg}</div>
                <div class="qr-url-row">
                  <code>${esc(primary.login_url)}</code>
                  <button type="button" class="btn-mini" data-qr-copy="${esc(primary.login_url)}">复制链接</button>
                </div>
                <ol class="wb-steps" style="text-align:left;margin-top:8px;">
                  <li>手机和这台电脑连<strong>同一个公司 Wi-Fi</strong>（先关掉 4G/5G 流量，别连访客 Wi-Fi）；</li>
                  <li>打开<strong>微信扫一扫</strong>或手机相机扫上方二维码，输账号密码即可按岗位权限看数；</li>
                  <li>如果还是提示连不上（常见于电脑防火墙拦截），点下面按钮让 AI 助手一键排查。</li>
                </ol>
                <div class="mb-actions" style="margin-top:8px">
                  <button type="button" class="btn-mini" data-qr-copy="${esc(lanFixPrompt)}">扫不上？复制给 AI 帮我排查</button>
                </div>
              </div>
            `
            : '<div class="mb-banner mb-err">未检测到本机公司 Wi-Fi 局域网地址，请确认电脑已连入公司 Wi-Fi。</div>';
          const extras =
            entries.length > 1
              ? `<div class="mb-card"><h4 class="mb-sec-hd">备用公司内网地址（主码连不上时可换扫）</h4>${entries
                  .slice(1)
                  .map(
                    (e) =>
                      `<div class="qr-url-row"><code>${esc(e.login_url)}</code><button type="button" class="btn-mini" data-qr-copy="${esc(e.login_url)}">复制</button></div>`,
                  )
                  .join("")}</div>`
              : "";
          content = `${cards}${extras}${renderTicketBox("lan")}`;
        }
      } else {
        const pub = qrData.public_entry;
        if (pub) {
          content = `
            <div class="mb-card qr-card">
              <div class="qr-svg-wrap">${pub.svg}</div>
              <div class="qr-url-row">
                <code>${esc(pub.login_url)}</code>
                <button type="button" class="btn-mini" data-qr-copy="${esc(pub.login_url)}">复制链接</button>
              </div>
              <p class="mb-hint">外网加密入口已开通（数据仍在自己电脑里，不上传云端）。出门拜访门店或在家时，直接用手机 4G/5G 扫码登录即可。</p>
            </div>
            ${renderTicketBox("public")}
          `;
        } else {
          const manageBtn = qrData.can_manage_remote
            ? '<button type="button" class="btn-mini" id="qr-open-remote-cfg">我已有外网网址，直接去填</button>'
            : '<p class="mb-hint">如需开通出门外网看数，请联系公司老板或管理员操作。</p>';
          content = `
            <div class="mb-card">
              <h4 class="mb-sec-hd">出门在外，用手机 4G/5G 也能随时看生意</h4>
              <div class="mb-banner mb-info" style="margin:8px 0;">
                <strong>放心：你的账本数据依然只存在自己电脑里，绝不上传云端。</strong>只是给手机开一条免费加密通道（保持这台电脑开机不断网，出门就能看）。
              </div>
              <p class="mb-hint" style="margin-bottom:6px;"><strong>傻瓜式 3 步开通（不用懂电脑，全程交给 AI 助手代办）：</strong></p>
              <ol class="wb-steps">
                <li>点击下面蓝色按钮，把一句话复制下来；</li>
                <li>直接粘贴发给你的 AI 助手（WorkBuddy / Cursor 等），让它 3 分钟自动装好免费加密通道并把专属网址填进后台；</li>
                <li>回到这里刷新，手机直接扫码就能出门用 4G/5G 看看板！</li>
              </ol>
              <div class="mb-actions" style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap;">
                <button type="button" class="btn-primary" data-qr-copy="${esc(publicEnablePrompt)}">一键复制给 AI 助手，3 分钟帮我开通</button>
                ${manageBtn}
              </div>
            </div>
            <details class="mb-card" style="margin-top:10px;">
              <summary style="cursor:pointer;font-weight:600;">给公司 IT / 技术人员的手动配置说明</summary>
              <ol class="wb-steps" style="margin-top:8px;">
                <li>安装免费 <code>cloudflared</code>（Cloudflare Tunnel）或 Tailscale / Nginx HTTPS，将本机 <code>http://127.0.0.1:${esc(boundPort)}</code> 安全转发为 HTTPS 域名（严禁裸露明文 HTTP 公网端口）；</li>
                <li>在管理员后台「外网与扫码设置」填入该 <code>https://...</code> 网址并点击连通性自检；</li>
                <li>保存后，本页将自动生成外网 HTTPS 二维码与 60 秒免密扫码授权码。</li>
              </ol>
            </details>
          `;
        }
      }

      openDrawerFn(
        "手机扫码看看板（离线二维码）",
        `<div class="mb-root" id="qr-drawer-root"><div id="qr-flash"></div>${tabs}${content}</div>`,
      );
      bindEvents();

      if (issuedTicket && issuedTicket.mode === activeTab) {
        countdownTimer = setInterval(() => {
          const el = document.getElementById("qr-countdown");
          if (!el) {
            stopTimer();
            return;
          }
          const left = Math.max(
            0,
            Math.ceil((new Date(issuedTicket.expires_at).getTime() - Date.now()) / 1000),
          );
          if (left <= 0) {
            el.className = "adm-badge off";
            el.textContent = "已过期，请重新生成";
            stopTimer();
          } else {
            el.textContent = `剩余 ${left} 秒`;
          }
        }, 1000);
      }
    }

    function showFlash(kind, msg) {
      const box = document.getElementById("qr-flash");
      if (!box) return;
      const banner = document.createElement("div");
      banner.className = "mb-banner " + (kind === "err" ? "mb-err" : "mb-ok");
      banner.textContent = String(msg == null ? "" : msg);
      box.replaceChildren(banner);
    }

    async function doIssue(mode) {
      try {
        const lanIp =
          mode === "lan" && qrData && qrData.lan_ips && qrData.lan_ips.length
            ? qrData.lan_ips[0]
            : "";
        issuedTicket = await API.post("/api/auth/qr/issue", {
          mode,
          lan_ip: lanIp,
          ttl_seconds: 60,
        });
        renderDrawer();
      } catch (err) {
        showFlash("err", err && err.message ? err.message : String(err));
      }
    }

    function bindEvents() {
      const root = document.getElementById("qr-drawer-root");
      if (!root) return;

      root.querySelectorAll("[data-qr-tab]").forEach((btn) => {
        btn.addEventListener("click", () => {
          activeTab = btn.getAttribute("data-qr-tab") || "lan";
          renderDrawer();
        });
      });

      root.querySelectorAll("[data-qr-copy]").forEach((btn) => {
        btn.addEventListener("click", () => {
          copyText(btn.getAttribute("data-qr-copy") || "", btn);
        });
      });

      const issueBtn = document.getElementById("qr-btn-issue");
      if (issueBtn) {
        issueBtn.addEventListener("click", () => doIssue(issueBtn.getAttribute("data-qr-mode") || "lan"));
      }
      const reissueBtn = document.getElementById("qr-btn-reissue");
      if (reissueBtn) {
        reissueBtn.addEventListener("click", () => doIssue(reissueBtn.getAttribute("data-qr-mode") || "lan"));
      }
      const revokeBtn = document.getElementById("qr-btn-revoke");
      if (revokeBtn) {
        revokeBtn.addEventListener("click", async () => {
          const qrId = Number(revokeBtn.getAttribute("data-qr-id"));
          try {
            await API.post(`/api/auth/qr/${qrId}/revoke`, {});
            issuedTicket = null;
            renderDrawer();
            showFlash("ok", "该扫码授权码已立即作废。");
          } catch (err) {
            showFlash("err", err && err.message ? err.message : String(err));
          }
        });
      }
      const cfgBtn = document.getElementById("qr-open-remote-cfg");
      if (cfgBtn) {
        cfgBtn.addEventListener("click", () => {
          stopTimer();
          if (global.SMBAdminUsers && typeof global.SMBAdminUsers.openRemoteSettings === "function") {
            global.SMBAdminUsers.openRemoteSettings();
          }
        });
      }
    }

    async function initHeader(openDrawer) {
      openDrawerFn = openDrawer;
      const btn = document.getElementById("btn-mobile-qr");
      if (!btn) return;
      btn.classList.remove("hidden");
      btn.addEventListener("click", async () => {
        issuedTicket = null;
        try {
          qrData = await API.get("/api/access/mobile-qr");
          activeTab = "lan";
          renderDrawer();
        } catch (err) {
          openDrawerFn(
            "手机扫码看看板",
            `<div class="mb-banner mb-err">${esc(err && err.message ? err.message : String(err))}</div>`,
          );
        }
      });
    }

    return { initHeader };
  }

  global.SMBMobileQr = createMobileQrController();
})(window);
