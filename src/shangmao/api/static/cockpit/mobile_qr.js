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
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(str).then(
          () => {
            if (btn) {
              const old = btn.textContent;
              btn.textContent = "已复制";
              setTimeout(() => {
                btn.textContent = old;
              }, 1800);
            }
          },
          () => {},
        );
      }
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
          <button type="button" class="mb-tab ${activeTab === "lan" ? "on" : ""}" data-qr-tab="lan">局域网扫码（公司 Wi-Fi）</button>
          <button type="button" class="mb-tab ${activeTab === "public" ? "on" : ""}" data-qr-tab="public">外网手机扫码（HTTPS）</button>
        </div>
      `;

      let content = "";
      if (activeTab === "lan") {
        const entries = qrData.lan_entries || [];
        const primary = entries[0];
        const cards = primary
          ? `
            <div class="mb-card qr-card">
              <div class="qr-svg-wrap">${primary.svg}</div>
              <div class="qr-url-row">
                <code>${esc(primary.login_url)}</code>
                <button type="button" class="btn-mini" data-qr-copy="${esc(primary.login_url)}">复制链接</button>
              </div>
              <p class="mb-hint">手机连上公司同一 Wi-Fi，用微信或相机扫码打开手机版登录页，员工输入各自账号密码即可按岗位权限看数。</p>
            </div>
          `
          : '<div class="mb-banner mb-err">未检测到本机局域网地址，请确认以 smb serve --lan 启动。</div>';
        const extras =
          entries.length > 1
            ? `<div class="mb-card"><h4 class="mb-sec-hd">其他可用局域网地址</h4>${entries
                .slice(1)
                .map(
                  (e) =>
                    `<div class="qr-url-row"><code>${esc(e.login_url)}</code><button type="button" class="btn-mini" data-qr-copy="${esc(e.login_url)}">复制</button></div>`,
                )
                .join("")}</div>`
            : "";
        content = `${cards}${extras}${renderTicketBox("lan")}`;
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
              <p class="mb-hint">外网 HTTPS 加密入口（来源：${pub.source === "env" ? "环境变量" : "后台配置"}）。外出拜访门店时用手机 4G/5G 直接扫码登录即可。</p>
            </div>
            ${renderTicketBox("public")}
          `;
        } else {
          const manageBtn = qrData.can_manage_remote
            ? '<button type="button" class="btn-primary" id="qr-open-remote-cfg">前往配置外网 HTTPS 域名</button>'
            : '<p class="mb-hint">请联系公司老板或管理员在「👥 账号与权限 → 外网与扫码设置」中配置 HTTPS 域名。</p>';
          content = `
            <div class="mb-card">
              <h4 class="mb-sec-hd">尚未配置外网手机 HTTPS 入口</h4>
              <p class="mb-hint">3 分钟免费安全穿透推荐方案（绝不暴露明文 HTTP 公网端口）：</p>
              <ol class="wb-steps">
                <li>安装免费 <code>cloudflared</code>（Cloudflare Tunnel），把本机 <code>http://127.0.0.1:8000</code> 映射为 HTTPS 域名；</li>
                <li>在管理员后台「外网与扫码设置」中填入该 <code>https://...</code> 域名并点击连通性自检；</li>
                <li>保存后，这里将自动生成外网 HTTPS 移动端二维码与 60 秒扫码授权码。</li>
              </ol>
              <div class="mb-actions" style="margin-top:8px">${manageBtn}</div>
            </div>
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
      box.innerHTML = `<div class="mb-banner ${kind === "err" ? "mb-err" : "mb-ok"}">${esc(msg)}</div>`;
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
