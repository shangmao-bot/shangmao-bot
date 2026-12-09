/* 啄客AI 本机回环一次性直达驾驶舱页（零内联脚本，严格 CSP，核销后即失效） */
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
            const raw = String(x.msg || "");
            if (raw.includes("at least")) return "本机直达凭证格式不完整，请重新运行 smb open-cockpit";
            if (raw) return raw;
          }
          return typeof x === "string" ? x : "凭证格式不正确";
        })
        .filter(Boolean);
      return msgs.length ? msgs.join("；") : String(fallback || "本机直达凭证无效");
    }
    if (typeof detail === "object" && detail.message) return String(detail.message);
    return String(fallback || "本机直达失败");
  }

  function showErr(msg) {
    const st = $("local-enter-status");
    const el = $("local-enter-error");
    if (st) st.classList.add("hidden");
    if (!el) return;
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  document.addEventListener("DOMContentLoaded", async () => {
    const q = new URLSearchParams(window.location.search);
    const token = (q.get("t") || "").trim();

    if (window.history && window.history.replaceState) {
      window.history.replaceState({}, document.title, "/local-enter");
    }

    if (!token) {
      showErr("未检测到有效的本机一次性直达凭证，请重新运行 smb open-cockpit，或前往登录页。");
      return;
    }

    try {
      const resp = await fetch("/api/auth/local-enter", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-SMB-CSRF": "1",
        },
        body: JSON.stringify({ token }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        showErr(formatDetail(data.detail, `本机直达凭证已失效或已被使用（HTTP ${resp.status}）`));
        return;
      }
      window.location.replace(data.redirect || "/cockpit");
    } catch (_err) {
      showErr("无法连接本地看板服务，请确认啄客AI 服务正在 127.0.0.1 运行。");
    }
  });
})();
