/* 商贸Bot 多账号登录页逻辑（零外链，严格 CSP） */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  function formatDetail(detail, fallback) {
    if (detail == null || detail === "") return String(fallback || "请求失败");
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      const msgs = detail
        .map((x) => {
          if (x && typeof x === "object") {
            const loc = Array.isArray(x.loc) ? x.loc[x.loc.length - 1] : "";
            const raw = String(x.msg || "");
            if (raw.includes("at most")) return `${loc ? loc + " " : ""}输入长度超出允许上限`;
            if (raw.includes("at least")) return `${loc ? loc + " " : ""}输入长度不足`;
            if (raw) return loc ? `${loc}: ${raw}` : raw;
          }
          return typeof x === "string" ? x : "输入格式不符合要求";
        })
        .filter(Boolean);
      return msgs.length ? msgs.join("；") : String(fallback || "输入参数校验失败");
    }
    if (typeof detail === "object" && detail.message) return String(detail.message);
    return String(fallback || "请求处理失败");
  }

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
      const st = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        showError(
          formatDetail(
            st.detail,
            `本地服务或数据库尚未就绪（HTTP ${resp.status}），请先运行 smb db start 与 smb db upgrade。`,
          ),
        );
      } else {
        if (st.needs_setup) {
          if ($("login-setup-tip")) $("login-setup-tip").classList.remove("hidden");
          if ($("login-setup-link")) $("login-setup-link").classList.remove("hidden");
        }
        if (st.demo_enabled && $("login-demo-link")) {
          $("login-demo-link").classList.remove("hidden");
        }
      }
    } catch (_err) {
      showError("无法连接本地服务，请确认啄客AI 服务与 PostgreSQL 正在运行。");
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
          let errText = formatDetail(data.detail, `登录失败（HTTP ${resp.status}）`);
          if (resp.status === 429 && !/分钟|秒/.test(errText)) {
            const ra = Number(resp.headers.get("Retry-After") || "0");
            if (ra > 0) {
              const waitHint = ra >= 60 ? `约 ${Math.ceil(ra / 60)} 分钟` : `${ra} 秒`;
              errText += `（请${waitHint}后重试）`;
            }
          }
          showError(errText);
          btn.disabled = false;
          btn.textContent = "登录";
          return;
        }
        let redirectTarget = data.redirect || "/cockpit";
        if (
          data.user &&
          data.user.must_change_password === true &&
          redirectTarget === "/cockpit"
        ) {
          redirectTarget = "/cockpit#change-password";
        }
        window.location.assign(redirectTarget);
      } catch (_err) {
        showError("无法连接本地服务，请确认服务正在运行。");
        btn.disabled = false;
        btn.textContent = "登录";
      }
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
