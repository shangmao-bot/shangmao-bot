/* 商贸Bot 多账号登录页逻辑（零外链，严格 CSP） */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  function safeNextFromQuery() {
    const q = new URLSearchParams(window.location.search);
    const raw = (q.get("next") || "").trim();
    if (!raw || !raw.startsWith("/") || raw.startsWith("//") || raw.includes("\\")) {
      return "";
    }
    if (raw === "/login" || raw === "/setup") return "";
    return raw;
  }

  function showError(msg) {
    const el = $("login-error");
    if (!el) return;
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function clearError() {
    const el = $("login-error");
    if (el) el.classList.add("hidden");
  }

  async function init() {
    try {
      const resp = await fetch("/api/auth/status", { credentials: "same-origin" });
      const st = await resp.json();
      if (st.needs_setup) {
        if ($("login-setup-tip")) $("login-setup-tip").classList.remove("hidden");
        if ($("login-setup-link")) $("login-setup-link").classList.remove("hidden");
      }
      if (st.demo_enabled && $("login-demo-link")) {
        $("login-demo-link").classList.remove("hidden");
      }
    } catch (_err) {
      /* ignore */
    }

    const form = $("login-form");
    if (!form) return;
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      clearError();

      const username = ($("login-username").value || "").trim();
      const password = $("login-password").value || "";
      const tenantId = ($("login-tenant").value || "").trim();
      if (!username || !password) {
        showError("请输入员工账号和密码。");
        return;
      }

      const btn = $("login-submit");
      btn.disabled = true;
      btn.textContent = "正在验证身份…";
      try {
        const resp = await fetch("/api/auth/login", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/json",
            "X-SMB-CSRF": "1",
          },
          body: JSON.stringify({
            username,
            password,
            tenant_id: tenantId,
            next_url: safeNextFromQuery(),
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          showError(data.detail || `登录失败（HTTP ${resp.status}）`);
          btn.disabled = false;
          btn.textContent = "登录";
          return;
        }
        window.location.assign(data.redirect || "/cockpit");
      } catch (_err) {
        showError("无法连接本地服务，请确认服务正在运行。");
        btn.disabled = false;
        btn.textContent = "登录";
      }
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
