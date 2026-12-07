/* 商贸Bot 四套工作台统一顶栏导航与移动端账号菜单（V21-WO-09，零外链，严格 CSP，零 XSS） */
(function (global) {
  "use strict";

  const ROLE_SHORT = {
    boss: "老板",
    admin: "管理员",
    finance: "财务",
    ops: "运营",
    scm: "供应链",
    sales: "业务员",
  };

  function isDemoQuery() {
    const q = new URLSearchParams(window.location.search);
    return q.get("demo") === "1";
  }

  function withDemo(path) {
    if (!isDemoQuery()) return path;
    if (/(?:^|[?&])demo=1(?:&|$)/.test(path)) return path;
    const hashIdx = path.indexOf("#");
    const base = hashIdx >= 0 ? path.slice(0, hashIdx) : path;
    const hash = hashIdx >= 0 ? path.slice(hashIdx) : "";
    return `${base}${base.includes("?") ? "&" : "?"}demo=1${hash}`;
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  async function fetchMe() {
    try {
      const resp = await fetch(withDemo("/api/auth/me"), { credentials: "same-origin" });
      if (!resp.ok) return null;
      return await resp.json();
    } catch (_err) {
      return null;
    }
  }

  async function doLogout() {
    try {
      await fetch("/api/auth/logout", {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-SMB-CSRF": "1", "Content-Type": "application/json" },
        body: "{}",
      });
    } finally {
      window.location.assign("/login");
    }
  }

  function triggerCockpitAction(buttonId, fallbackHash) {
    const targetBtn = document.getElementById(buttonId);
    if (targetBtn && !targetBtn.classList.contains("hidden")) {
      targetBtn.click();
      return;
    }
    window.location.assign(withDemo(`/cockpit#${fallbackHash}`));
  }

  function renderDesktopUnifiedBar(host, me) {
    const active = host.getAttribute("data-active") || "";
    if (active === "cockpit") {
      host.className = "smb-ubar smb-ubar-hidden";
      const radarLink = document.getElementById("hd-radar-link");
      if (radarLink && me && me.role !== "sales") {
        radarLink.classList.remove("hidden");
        radarLink.setAttribute("href", withDemo("/radar"));
      }
      return;
    }
    host.className = "smb-ubar";
    host.setAttribute("role", "navigation");
    host.setAttribute("aria-label", "啄客AI 全局工作台导航");

    const inner = el("div", "smb-ubar-inner");
    const left = el("div", "smb-ubar-left");
    const right = el("div", "smb-ubar-right");

    const brand = el("a", "smb-ubar-brand");
    brand.href = withDemo("/cockpit");
    const brandImg = document.createElement("img");
    brandImg.className = "smb-ubar-logo";
    brandImg.src = "/static/brand/logo-mark-micro-dark.svg";
    brandImg.alt = "";
    brandImg.width = 20;
    brandImg.height = 20;
    brand.appendChild(brandImg);
    brand.appendChild(el("span", "", "啄客AI"));
    left.appendChild(brand);

    const navItems = [
      { id: "cockpit", label: "🏛 经营全貌驾驶舱", href: withDemo("/cockpit") },
      { id: "v2", label: "✅ 今日要办与核验", href: withDemo("/v2") },
      { id: "home", label: "📄 原单与本体", href: withDemo("/?classic=1") },
    ];
    if (me && me.role !== "sales") {
      navItems.splice(1, 0, {
        id: "radar",
        label: "🎯 售点雷达",
        href: withDemo("/radar"),
      });
    }
    navItems.forEach((item) => {
      const a = el("a", `smb-ubar-link${active === item.id ? " active" : ""}`, item.label);
      a.href = item.href;
      left.appendChild(a);
    });

    if (me && me.can_manage_users) {
      const btnAdmin = el("button", "smb-ubar-btn", "👥 权限管理");
      btnAdmin.type = "button";
      btnAdmin.addEventListener("click", () => triggerCockpitAction("btn-admin-users", "admin-users"));
      left.appendChild(btnAdmin);

      const btnUpd = el("button", "smb-ubar-btn", "📦 看板热更新");
      btnUpd.type = "button";
      btnUpd.addEventListener("click", () =>
        triggerCockpitAction("btn-updates-center", "updates-center"),
      );
      left.appendChild(btnUpd);
    }

    if (me) {
      const userBox = el("span", "smb-ubar-user");
      userBox.appendChild(el("span", "", me.display_name || me.user_id || "已登录"));
      const roleCls = me.is_demo
        ? "smb-ubar-role demo"
        : me.role === "sales"
          ? "smb-ubar-role sales"
          : "smb-ubar-role";
      const roleTxt = me.is_demo
        ? "脱敏演示版 · 零真实企业信息"
        : ROLE_SHORT[me.role] || me.role;
      userBox.appendChild(el("span", roleCls, roleTxt));
      right.appendChild(userBox);

      const btnQr = el("button", "smb-ubar-btn subtle", "📱 手机扫码");
      btnQr.type = "button";
      btnQr.addEventListener("click", () => triggerCockpitAction("btn-mobile-qr", "mobile-qr"));
      right.appendChild(btnQr);

      if (me.auth_method === "session") {
        const btnAi = el("button", "smb-ubar-btn subtle");
        btnAi.type = "button";
        const aiImg = document.createElement("img");
        aiImg.className = "smb-ubar-bot-ico";
        aiImg.src = "/static/brand/logo-mark-micro-dark.svg";
        aiImg.alt = "";
        aiImg.width = 15;
        aiImg.height = 15;
        btnAi.appendChild(aiImg);
        btnAi.appendChild(el("span", "", "AI工作台"));
        btnAi.addEventListener("click", () =>
          triggerCockpitAction("btn-ai-workbench", "ai-workbench"),
        );
        right.appendChild(btnAi);

        const btnPw = el("button", "smb-ubar-btn subtle", "修改密码");
        btnPw.type = "button";
        btnPw.addEventListener("click", () =>
          triggerCockpitAction("btn-auth-passwd", "change-password"),
        );
        right.appendChild(btnPw);

        const btnOut = el("button", "smb-ubar-btn subtle danger", "退出登录");
        btnOut.type = "button";
        btnOut.addEventListener("click", doLogout);
        right.appendChild(btnOut);
      }
    } else {
      const aLogin = el("a", "smb-ubar-btn subtle", "员工登录");
      aLogin.href = `/login?next=${encodeURIComponent(window.location.pathname || "/cockpit")}`;
      right.appendChild(aLogin);

      const aSetup = el("a", "smb-ubar-link", "首次初始化");
      aSetup.href = "/setup";
      right.appendChild(aSetup);
    }

    inner.appendChild(left);
    inner.appendChild(right);
    host.replaceChildren(inner);
  }

  function bindMobileAccountSheet(me) {
    const pill = document.getElementById("m-role-pill");
    const sheet = document.getElementById("m-sheet");
    const titleEl = document.getElementById("m-sheet-title");
    const bodyEl = document.getElementById("m-sheet-body");
    const footEl = document.getElementById("m-sheet-foot");
    if (!pill || !sheet || !titleEl || !bodyEl) return;

    if (me) {
      const roleLbl = ROLE_SHORT[me.role] || me.role || "";
      pill.textContent = me.is_demo
        ? `演示 · ${roleLbl} ▾`
        : `${me.display_name || me.user_id} · ${roleLbl} ▾`;
      pill.dataset.smbUnifiedBound = "1";
    }
    pill.style.cursor = "pointer";
    pill.setAttribute("role", "button");
    pill.setAttribute("tabindex", "0");
    pill.setAttribute("aria-label", "打开账号与工作台切换菜单");

    function openAccountSheet() {
      titleEl.textContent = "账号与工作台切换";
      if (footEl) footEl.classList.add("hidden");
      const wrap = el("div", "");
      wrap.style.display = "flex";
      wrap.style.flexDirection = "column";
      wrap.style.gap = "10px";

      if (me) {
        const info = el("div", "");
        info.style.padding = "10px 12px";
        info.style.borderRadius = "10px";
        info.style.background = "#eff6ff";
        info.style.fontSize = "13px";
        info.textContent = `当前登录：${me.display_name || me.user_id}（${ROLE_SHORT[me.role] || me.role}）`;
        wrap.appendChild(info);
      }

      const links = [
        { label: "🏛 经营全貌驾驶舱（电脑版）", href: withDemo("/cockpit") },
        { label: "✅ 今日要办与核验（V2.0）", href: withDemo("/v2") },
        { label: "📄 原单与本体工作台", href: withDemo("/?classic=1") },
      ];
      if (me && me.role !== "sales") {
        links.splice(1, 0, { label: "🎯 售点雷达与五大清单", href: withDemo("/radar") });
      }
      if (me && me.can_manage_users) {
        links.push({ label: "👥 权限与账号管理", href: withDemo("/cockpit#admin-users") });
        links.push({ label: "📦 看板市场与热更新", href: withDemo("/cockpit#updates-center") });
      }
      links.forEach((lk) => {
        const a = el("a", "m-btn-ghost", lk.label);
        a.href = lk.href;
        a.style.display = "block";
        a.style.textAlign = "left";
        a.style.textDecoration = "none";
        a.style.padding = "10px 12px";
        wrap.appendChild(a);
      });

      if (me && me.auth_method === "session") {
        const pwLink = el("a", "m-btn-ghost", "🔑 修改我的登录密码");
        pwLink.href = withDemo("/cockpit#change-password");
        pwLink.style.display = "block";
        pwLink.style.textAlign = "left";
        pwLink.style.textDecoration = "none";
        pwLink.style.padding = "10px 12px";
        wrap.appendChild(pwLink);

        const outBtn = el("button", "m-btn-primary", "退出当前账号");
        outBtn.type = "button";
        outBtn.style.background = "#dc2626";
        outBtn.addEventListener("click", doLogout);
        wrap.appendChild(outBtn);
      } else if (!me) {
        const loginA = el("a", "m-btn-primary", "前往员工登录");
        loginA.href = "/login?next=/m";
        loginA.style.display = "block";
        loginA.style.textAlign = "center";
        loginA.style.textDecoration = "none";
        wrap.appendChild(loginA);
      }

      bodyEl.replaceChildren(wrap);
      sheet.classList.remove("hidden");
      sheet.setAttribute("aria-hidden", "false");
    }

    pill.addEventListener("click", openAccountSheet);
    pill.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        openAccountSheet();
      }
    });
  }

  function handleCockpitDeepLinkHash() {
    const hash = (window.location.hash || "").replace(/^#/, "");
    const hashMap = {
      "admin-users": "btn-admin-users",
      "updates-center": "btn-updates-center",
      "mobile-qr": "btn-mobile-qr",
      "ai-workbench": "btn-ai-workbench",
      "change-password": "btn-auth-passwd",
    };
    const btnId = hashMap[hash];
    if (!btnId) return;
    let attempts = 0;
    const timer = setInterval(() => {
      attempts += 1;
      const btn = document.getElementById(btnId);
      if (btn && !btn.classList.contains("hidden")) {
        clearInterval(timer);
        if (window.history && window.history.replaceState) {
          window.history.replaceState(null, "", window.location.pathname + window.location.search);
        }
        btn.click();
      } else if (attempts >= 25) {
        clearInterval(timer);
      }
    }, 120);
  }

  async function init() {
    const me = await fetchMe();
    const host = document.getElementById("smb-unified-bar");
    if (host) {
      renderDesktopUnifiedBar(host, me);
    }
    if (document.getElementById("m-role-pill")) {
      bindMobileAccountSheet(me);
    }
    if (window.location.pathname === "/cockpit") {
      handleCockpitDeepLinkHash();
    }
  }

  document.addEventListener("DOMContentLoaded", init);
  global.SMBUnifiedNav = { init };
})(window);
