/* 商贸Bot「AI 工作台接入（WorkBuddy / Claude / Cursor MCP）」抽屉控制器（V21-WO-10，零内联脚本） */
(function (global) {
  "use strict";

  const API = global.SMBAPI;
  const esc = (v) => (API && API.escHtml ? API.escHtml(v) : String(v == null ? "" : v));

  function fmtTime(iso) {
    if (!iso) return "—";
    try {
      return new Date(iso).toLocaleString("zh-CN", { hour12: false });
    } catch (_e) {
      return String(iso);
    }
  }

  async function copyText(str) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(str);
        return true;
      } catch (_e) {
        /* fallback */
      }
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
    return ok;
  }

  function statusBadge(st) {
    if (st === "active") return '<span class="adm-badge ok">生效中</span>';
    if (st === "revoked") return '<span class="adm-badge off">已吊销</span>';
    if (st === "user_disabled") return '<span class="adm-badge off">账号已停用</span>';
    return '<span class="adm-badge off">已过期</span>';
  }

  function createController() {
    let me = null;
    let openDrawerFn = null;
    let activeTab = "mine";
    let myTokens = [];
    let allTokens = [];
    let snippets = null;
    let freshlyIssued = null;
    let flashMsg = null;

    function setWideDrawer(isWide) {
      const panel = document.querySelector("#ck-drawer .drawer-panel");
      if (panel) panel.classList.toggle("wide", Boolean(isWide));
    }

    async function loadData() {
      const mine = await API.get("/api/auth/api-tokens");
      myTokens = mine.tokens || [];
      snippets = mine.snippets || null;
      if (me && me.can_manage_users) {
        const adm = await API.get("/api/admin/api-tokens");
        allTokens = adm.tokens || [];
      }
    }

    function renderTokenRows(rows, isAdminTab) {
      if (!rows.length) {
        return '<p class="mb-hint">暂未签发只读密钥。在上方点击「生成个人只读密钥」即可接入 WorkBuddy。</p>';
      }
      return rows
        .map((t) => {
          const ownerInfo = isAdminTab
            ? `<span class="adm-username">${esc(t.display_name)} (@${esc(t.username)} · ${esc(t.role)})</span>`
            : "";
          const revokeBtn =
            t.status === "active"
              ? `<button type="button" class="btn-mini adm-danger" data-ai-revoke="${esc(t.token_id)}" data-ai-scope="${isAdminTab ? "admin" : "mine"}">立即吊销</button>`
              : "";
          return `
            <div class="mb-manage-row">
              <div class="adm-user-main">
                <div class="adm-user-title">
                  <strong>${esc(t.label)}</strong>
                  <span class="adm-username">${esc(t.token_prefix)}…</span>
                  ${statusBadge(t.status)}
                  ${ownerInfo}
                </div>
                <div class="mb-hint">
                  权限：仅只读（readonly） · 到期：${esc(fmtTime(t.expires_at))} · 最近调用：${esc(fmtTime(t.last_used_at))}
                </div>
              </div>
              <div class="mb-row-ctrl">${revokeBtn}</div>
            </div>
          `;
        })
        .join("");
    }

    function renderDrawer() {
      if (!openDrawerFn) return;
      setWideDrawer(true);

      const banner = flashMsg
        ? `<div class="mb-banner ${flashMsg.kind === "err" ? "mb-err" : "mb-ok"}">${esc(flashMsg.text)}</div>`
        : "";

      const adminTabBtn =
        me && me.can_manage_users
          ? `<button type="button" class="mb-tab ${activeTab === "admin" ? "on" : ""}" data-ai-tab="admin">全员密钥审计与吊销（${allTokens.length}）</button>`
          : "";

      const tabsHtml = `
        <div class="mb-tabs" role="tablist">
          <button type="button" class="mb-tab ${activeTab === "mine" ? "on" : ""}" data-ai-tab="mine">我的只读密钥与 WorkBuddy 配置（${myTokens.length}）</button>
          ${adminTabBtn}
        </div>
      `;

      let bodyHtml = "";
      if (activeTab === "mine") {
        const activeSnip = (freshlyIssued && freshlyIssued.snippets) || snippets || {};
        const issuedBox = freshlyIssued
          ? `
            <div class="mb-card" style="border:2px solid #2563eb;background:#eff6ff;margin-bottom:12px;">
              <div class="mb-card-hd">
                <strong>新签发只读密钥（仅展示这一次，请立刻复制保存）</strong>
                <button type="button" class="btn-mini" id="btn-copy-raw-token">复制密钥</button>
              </div>
              <pre class="v2-pre" id="ai-fresh-token" style="user-select:all;margin:6px 0;">${esc(freshlyIssued.token)}</pre>
              <div class="mb-hint">下方 3 行 MCP 配置已自动填入本密钥，可直接一键复制粘贴到 WorkBuddy / Claude Desktop / Cursor。</div>
            </div>
          `
          : "";

        bodyHtml = `
          <div class="mb-banner mb-info">
            通过只读 MCP 直连，AI 工作台可实时查询与网页驾驶舱 100% 同口径的确定性经营数字（含热更新看板）；
            严格按您的岗位（${esc(me ? me.role_label || me.role : "")}）做数据库层权限隔离，绝不允许写库或让模型自己算账。
          </div>
          ${issuedBox}
          <form id="ai-create-token-form" class="mb-card" style="margin-bottom:12px;">
            <div class="mb-card-hd"><strong>生成个人只读密钥</strong></div>
            <div class="v2-form" style="margin-top:8px;">
              <label>密钥备注
                <input type="text" id="ai-tok-label" value="我的 WorkBuddy 只读密钥" maxlength="80" required>
              </label>
              <label>有效期
                <select id="ai-tok-ttl">
                  <option value="30">30 天</option>
                  <option value="90" selected>90 天（推荐）</option>
                  <option value="180">180 天</option>
                  <option value="365">365 天</option>
                </select>
              </label>
              <button type="submit" class="btn-primary">一键生成只读密钥</button>
            </div>
          </form>

          <div class="mb-card" style="margin-bottom:12px;">
            <div class="mb-card-hd">
              <strong>方式一：本机零网络直连配置（stdio，推荐本机 WorkBuddy / Claude / Cursor）</strong>
              <button type="button" class="btn-mini" data-ai-copy="stdio">一键复制</button>
            </div>
            <pre class="v2-pre" id="ai-snip-stdio" style="margin:6px 0;overflow:auto;">${esc(activeSnip.stdio_json || "")}</pre>
          </div>

          <div class="mb-card" style="margin-bottom:12px;">
            <div class="mb-card-hd">
              <strong>方式二：局域网 / 外网 HTTPS 直连配置（streamable-http）</strong>
              <button type="button" class="btn-mini" data-ai-copy="http">一键复制</button>
            </div>
            <div class="mb-hint" style="margin-top:4px;">请先在本机启动：<code>smb mcp-serve --transport streamable-http --port 8100</code></div>
            <pre class="v2-pre" id="ai-snip-http" style="margin:6px 0;overflow:auto;">${esc(activeSnip.streamable_http_json || "")}</pre>
          </div>

          <div class="mb-card">
            <div class="mb-card-hd"><strong>我已签发的只读密钥</strong></div>
            <div class="mb-manage-list">${renderTokenRows(myTokens, false)}</div>
          </div>
        `;
      } else {
        bodyHtml = `
          <div class="mb-banner mb-info">
            此处列出全公司所有员工签发的 AI 工作台只读密钥。员工离职或转岗时，除了停用账号会自动失效外，您也可以在此单独一键吊销其密钥，下一次调用立即被拒。
          </div>
          <div class="mb-manage-list">${renderTokenRows(allTokens, true)}</div>
        `;
      }

      openDrawerFn("啄客AI 工作台接入（WorkBuddy / MCP 只读直连）", `${banner}${tabsHtml}${bodyHtml}`);

      const drawerBody = document.getElementById("drawer-body");
      if (!drawerBody) return;

      drawerBody.querySelectorAll("[data-ai-tab]").forEach((btn) => {
        btn.addEventListener("click", () => {
          activeTab = btn.getAttribute("data-ai-tab") || "mine";
          flashMsg = null;
          renderDrawer();
        });
      });

      const form = drawerBody.querySelector("#ai-create-token-form");
      if (form) {
        form.addEventListener("submit", async (ev) => {
          ev.preventDefault();
          const labelInput = drawerBody.querySelector("#ai-tok-label");
          const ttlInput = drawerBody.querySelector("#ai-tok-ttl");
          const label = (labelInput && labelInput.value ? labelInput.value.trim() : "") || "WorkBuddy 只读密钥";
          const ttlDays = Number(ttlInput && ttlInput.value ? ttlInput.value : 90) || 90;
          try {
            const res = await API.post("/api/auth/api-tokens", { label, ttl_days: ttlDays });
            freshlyIssued = res;
            flashMsg = { kind: "ok", text: "个人只读密钥已生成，请立刻复制保存（关闭窗口后不再显示明文）。" };
            await loadData();
            renderDrawer();
          } catch (err) {
            flashMsg = { kind: "err", text: `生成失败：${err.message || err}` };
            renderDrawer();
          }
        });
      }

      const btnCopyRaw = drawerBody.querySelector("#btn-copy-raw-token");
      if (btnCopyRaw && freshlyIssued && freshlyIssued.token) {
        btnCopyRaw.addEventListener("click", async () => {
          const ok = await copyText(freshlyIssued.token);
          btnCopyRaw.textContent = ok ? "已复制 ✓" : "请手动全选复制";
        });
      }

      drawerBody.querySelectorAll("[data-ai-copy]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const which = btn.getAttribute("data-ai-copy");
          const pre = drawerBody.querySelector(which === "stdio" ? "#ai-snip-stdio" : "#ai-snip-http");
          if (!pre) return;
          const ok = await copyText(pre.textContent || "");
          btn.textContent = ok ? "已复制 ✓" : "复制失败";
        });
      });

      drawerBody.querySelectorAll("[data-ai-revoke]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const tid = btn.getAttribute("data-ai-revoke");
          const scope = btn.getAttribute("data-ai-scope");
          if (!tid) return;
          try {
            const url =
              scope === "admin"
                ? `/api/admin/api-tokens/${encodeURIComponent(tid)}/revoke`
                : `/api/auth/api-tokens/${encodeURIComponent(tid)}/revoke`;
            await API.post(url, {});
            flashMsg = { kind: "ok", text: `密钥 #${tid} 已立即吊销。` };
            await loadData();
            renderDrawer();
          } catch (err) {
            flashMsg = { kind: "err", text: `吊销失败：${err.message || err}` };
            renderDrawer();
          }
        });
      });
    }

    async function openPanel() {
      flashMsg = null;
      freshlyIssued = null;
      try {
        await loadData();
        renderDrawer();
      } catch (err) {
        if (openDrawerFn) {
          openDrawerFn(
            "啄客AI 工作台接入（WorkBuddy）",
            `<div class="mb-banner mb-err">加载密钥信息失败：${esc(err.message || err)}</div>`,
          );
        }
      }
    }

    async function initHeader(openDrawer) {
      openDrawerFn = openDrawer;
      const btn = document.getElementById("btn-ai-workbench");
      if (!btn) return;
      try {
        me = await API.get("/api/auth/me");
      } catch (_e) {
        return;
      }
      if (me && me.auth_method === "session" && !me.is_demo && !me.read_only_token) {
        btn.classList.remove("hidden");
        btn.addEventListener("click", openPanel);
      }
    }

    return { initHeader, openPanel };
  }

  global.SMBAiWorkbench = createController();
})(window);
