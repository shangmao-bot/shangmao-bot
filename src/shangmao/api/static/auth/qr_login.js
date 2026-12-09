/* 商贸Bot 60 秒一次性手机扫码核销页（使用 POST 防止预取误消费，零外链，严格 CSP） */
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
            if (raw.includes("at least")) return "授权码格式不完整或已被截断，请重新扫码";
            if (raw.includes("at most")) return "授权码长度超出上限";
            if (raw) return raw;
          }
          return typeof x === "string" ? x : "输入格式不符合要求";
        })
        .filter(Boolean);
      return msgs.length ? msgs.join("；") : String(fallback || "授权码格式不正确");
    }
    if (typeof detail === "object" && detail.message) return String(detail.message);
    return String(fallback || "授权码核销失败");
  }

  function showErr(msg) {
    const el = $("qr-error");
    if (!el) return;
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  document.addEventListener("DOMContentLoaded", () => {
    const q = new URLSearchParams(window.location.search);
    const token = (q.get("t") || "").trim();
    const btn = $("btn-qr-confirm");
    const statusEl = $("qr-status");

    // 清除地址栏中的一次性票据，避免截图或历史记录残留
    if (token && window.history && window.history.replaceState) {
      window.history.replaceState({}, document.title, "/qr-login");
    }

    if (!token) {
      if (statusEl) statusEl.classList.add("hidden");
      showErr("未检测到有效的扫码授权码，请在电脑端重新生成 60 秒二维码，或直接用账号密码登录。");
      if (btn) btn.disabled = true;
      return;
    }

    if (!btn) return;
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      btn.textContent = "正在核销授权码…";
      try {
        const resp = await fetch("/api/auth/qr/redeem", {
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
          showErr(formatDetail(data.detail, `授权码已失效或已被使用（HTTP ${resp.status}）`));
          btn.textContent = "授权码不可用";
          return;
        }
        if (statusEl) {
          statusEl.className = "auth-banner ok";
          statusEl.textContent = "登录成功，正在进入手机看板…";
        }
        window.location.assign(data.redirect || "/m");
      } catch (_err) {
        showErr("无法连接服务器，请确认手机与公司电脑处于同一网络或外网 HTTPS 隧道已开启。");
        btn.disabled = false;
        btn.textContent = "重试确认授权";
      }
    });
  });
})();
