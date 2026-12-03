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
        const roleName = me ? me.role_label || me.role : "";
        const issuedBox = freshlyIssued
          ? `
            <div class="mb-card" style="border:2px solid #2563eb;background:#eff6ff;margin-bottom:12px;">
              <div class="mb-card-hd">
                <strong>专属连接密钥已生成（只在这次显示，请马上复制）</strong>
                <button type="button" class="btn-mini" id="btn-copy-raw-token">仅复制密钥</button>
              </div>
              <pre class="v2-pre" id="ai-fresh-token" style="user-select:all;margin:6px 0;">${esc(freshlyIssued.token)}</pre>
              <div class="mb-hint" style="margin-bottom:8px;">最省事做法：直接点下面蓝色按钮，把话粘贴发给 WorkBuddy，它自己 10 秒钟就会接好并帮你查数测试！</div>
              <div class="mb-actions">
                <button type="button" class="btn-primary" data-ai-copy="prompt">一键复制给 WorkBuddy（发过去让它自动接好）</button>
              </div>
            </div>
          `
          : "";

        bodyHtml = `
          <div class="mb-banner mb-info">
            <strong>接上 WorkBuddy 后有什么用？</strong><br>
            以后不用天天打开网页翻报表，直接在 WorkBuddy（或 Cursor / Claude）聊天框用大白话问「昨天卖了多少钱」「哪家大客户掉单了」「哪些货快临期」，AI 就会直接从你电脑里的账本报出和看板一模一样的准确数字。<br>
            <strong>放心用：</strong>只查不改、不让 AI 瞎估数，且严格按你当前身份（<strong>${esc(roleName)}</strong>）控制能看到的范围（业务员看不到进价和毛利）。
          </div>
          ${issuedBox}
          <div class="mb-card" style="margin-bottom:12px;">
            <div class="mb-card-hd"><strong>傻瓜式 2 步就能接上（完全不用懂代码）</strong></div>
            <ol class="wb-steps" style="margin-top:6px;">
              <li><strong>第 1 步：</strong>点下面「生成我的专属连接密钥」（每个员工各自生成，离职可随时作废）；</li>
              <li><strong>第 2 步：</strong>点「一键复制给 WorkBuddy」，直接粘贴发给你的 WorkBuddy 对话框，它自己就会接好并测通！</li>
            </ol>
          </div>
          <form id="ai-create-token-form" class="mb-card" style="margin-bottom:12px;">
            <div class="mb-card-hd"><strong>第 1 步：生成我的专属连接密钥</strong></div>
            <div class="v2-form" style="margin-top:8px;">
              <label>给这个密钥起个名字（方便日后管理）
                <input type="text" id="ai-tok-label" value="我的 WorkBuddy 连接" maxlength="80" required>
              </label>
              <label>有效期限
                <select id="ai-tok-ttl">
                  <option value="30">30 天</option>
                  <option value="90" selected>90 天（推荐）</option>
                  <option value="180">180 天</option>
                  <option value="365">365 天</option>
                </select>
              </label>
              <button type="submit" class="btn-primary">一键生成专属连接密钥</button>
            </div>
          </form>

          <div class="mb-card" style="margin-bottom:12px;">
            <div class="mb-card-hd">
              <strong>第 2 步：把配置交给本机 WorkBuddy 自动接好（推荐）</strong>
              <div style="display:flex;gap:6px;flex-wrap:wrap;">
                <button type="button" class="btn-primary" data-ai-copy="prompt">一键复制给 WorkBuddy</button>
                <button type="button" class="btn-mini" data-ai-copy="stdio">仅复制配置代码</button>
              </div>
            </div>
            <div class="mb-hint" style="margin-top:4px;">${freshlyIssued ? "下方配置已自动填入你刚生成的密钥，直接点上方「一键复制给 WorkBuddy」发过去就行。" : "先完成上面第 1 步生成密钥后，下方配置会自动填好你的真实密钥。"}</div>
            <pre class="v2-pre" id="ai-snip-stdio" style="margin:6px 0;overflow:auto;">${esc(activeSnip.stdio_json || "")}</pre>
          </div>

          <details class="mb-card" style="margin-bottom:12px;">
            <summary style="cursor:pointer;font-weight:600;">进阶：跨电脑 / 远程连接配置（技术人员看）</summary>
            <div style="margin-top:8px;">
              <div class="mb-card-hd">
                <strong>局域网 / 外网 HTTPS 直连配置（streamable-http）</strong>
                <button type="button" class="btn-mini" data-ai-copy="http">复制远程配置</button>
              </div>
              <div class="mb-hint" style="margin-top:4px;">需先在本机启动服务：<code>smb mcp-serve --transport streamable-http --port 8100</code></div>
              <pre class="v2-pre" id="ai-snip-http" style="margin:6px 0;overflow:auto;">${esc(activeSnip.streamable_http_json || "")}</pre>
            </div>
          </details>

          <div class="mb-card">
            <div class="mb-card-hd"><strong>我已生成的连接密钥（不用时可随时作废）</strong></div>
            <div class="mb-manage-list">${renderTokenRows(myTokens, false)}</div>
          </div>
        `;
      } else {
        bodyHtml = `
          <div class="mb-banner mb-info">
            这里展示全公司所有员工生成的 AI 连接密钥。员工离职或换岗时，除了停用账号会自动失效外，您也可以在这里一键作废，作废后立刻无法再查公司账本。
          </div>
          <div class="mb-manage-list">${renderTokenRows(allTokens, true)}</div>
        `;
      }

      openDrawerFn("连接 WorkBuddy / AI 助手（大白话查生意）", `${banner}${tabsHtml}${bodyHtml}`);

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
          const pre = drawerBody.querySelector(which === "http" ? "#ai-snip-http" : "#ai-snip-stdio");
          if (!pre) return;
          const rawJson = pre.textContent || "";
          const payload =
            which === "prompt"
              ? "请帮我把下面这段「啄客AI 本机只读账本」MCP 配置接入到我当前的 WorkBuddy（或 AI 助手）设置里，接好后帮我试查一下「经营概况」，确认已经连上：\n\n```json\n" +
                rawJson +
                "\n```"
              : rawJson;
          const ok = await copyText(payload);
          const oldText = btn.textContent;
          btn.textContent = ok ? "已复制 ✓" : "复制失败";
          setTimeout(() => {
            btn.textContent = oldText;
          }, 2000);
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
