/* 商贸Bot 首位管理员开箱初始化页逻辑（零外链，严格 CSP） */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  function showError(msg) {
    const el = $("setup-error");
    if (!el) return;
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function clearError() {
    const el = $("setup-error");
    if (el) el.classList.add("hidden");
  }

  async function init() {
    const notice = $("setup-notice");
    const form = $("setup-form");
    const demoLink = $("setup-demo-link");

    try {
      const resp = await fetch("/api/auth/status", { credentials: "same-origin" });
      const st = await resp.json();
      if (st.demo_enabled && demoLink) {
        demoLink.classList.remove("hidden");
      }
      if (!st.needs_setup) {
        if (notice) {
          notice.className = "auth-banner ok";
          notice.textContent = "系统已完成管理员初始化，请直接前往登录页使用员工账号登录。";
        }
        if (form) form.classList.add("hidden");
        return;
      }
      if (notice) {
        notice.textContent = "当前实例尚未创建管理员。创建完成后即可在驾驶舱里为财务、运营、供应链和业务员分配独立账号。";
      }
    } catch (_err) {
      if (notice) {
        notice.className = "auth-banner err";
        notice.textContent = "无法连接本地服务，请确认经销商AI参谋服务与 PostgreSQL 正在运行。";
      }
    }

    if (!form) return;
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      clearError();

      const tenantId = ($("setup-tenant").value || "").trim() || "default";
      const username = ($("setup-username").value || "").trim();
      const displayName = ($("setup-name").value || "").trim();
      const role = $("setup-role").value || "boss";
      const password = $("setup-password").value || "";
      const password2 = $("setup-password2").value || "";

      if (!username || !displayName) {
        showError("请填写管理员登录账号和姓名。");
        return;
      }
      if (password.length < 10 || !/[A-Za-z]/.test(password) || !/[0-9]/.test(password)) {
        showError("密码至少需要 10 位，且同时包含英文字母和数字。");
        return;
      }
      if (password !== password2) {
        showError("两次输入的密码不一致，请重新确认。");
        return;
      }

      const btn = $("setup-submit");
      btn.disabled = true;
      btn.textContent = "正在创建管理员…";
      try {
        const resp = await fetch("/api/auth/setup", {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "Content-Type": "application/json",
            "X-SMB-CSRF": "1",
          },
          body: JSON.stringify({
            tenant_id: tenantId,
            username,
            display_name: displayName,
            role,
            password,
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          showError(data.detail || `初始化失败（HTTP ${resp.status}）`);
          btn.disabled = false;
          btn.textContent = "创建管理员并进入驾驶舱";
          return;
        }
        window.location.assign(data.redirect || "/cockpit");
      } catch (_err) {
        showError("网络请求失败，请检查服务是否正常。");
        btn.disabled = false;
        btn.textContent = "创建管理员并进入驾驶舱";
      }
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
