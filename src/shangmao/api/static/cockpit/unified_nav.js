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

  let serverDemoMode = null;

  function isDemoQuery() {
    if (typeof serverDemoMode === "boolean") return serverDemoMode;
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
      const me = await resp.json();
      if (me && typeof me.is_demo === "boolean") serverDemoMode = me.is_demo;
      return me;
    } catch (_err) {
      return null;
    }
  }

  async function doLogout() {
    if (window.SMBAIAdvisor) {
      if (typeof window.SMBAIAdvisor.beginLogout === "function") {
        window.SMBAIAdvisor.beginLogout();
      }
      if (typeof window.SMBAIAdvisor.reset === "function") {
        window.SMBAIAdvisor.reset();
      }
    }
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
    window.location.assign(withDemo(`/cockpit?desktop=1#${fallbackHash}`));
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
        { label: "🏛 经营全貌驾驶舱（电脑版）", href: withDemo("/cockpit?desktop=1") },
        { label: "✅ 今日要办与核验（V2.0）", href: withDemo("/v2") },
        { label: "📄 原单与本体工作台", href: withDemo("/?classic=1") },
      ];
      if (me && me.role !== "sales") {
        links.splice(1, 0, { label: "🎯 售点雷达与五大清单", href: withDemo("/radar") });
      }
      if (me && me.can_manage_users) {
        links.push({
          label: "👥 权限与账号管理",
          href: withDemo("/cockpit?desktop=1#admin-users"),
        });
        links.push({
          label: "📦 看板市场与热更新",
          href: withDemo("/cockpit?desktop=1#updates-center"),
        });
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
        const pwBtn = el("button", "m-btn-ghost", "🔑 修改我的登录密码");
        pwBtn.type = "button";
        pwBtn.style.display = "block";
        pwBtn.style.width = "100%";
        pwBtn.style.textAlign = "left";
        pwBtn.style.padding = "10px 12px";
        pwBtn.addEventListener("click", () => openMobileChangePasswordSheet(false));
        wrap.appendChild(pwBtn);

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

  function mountTopWarningBanner(id, message, actionLabel, onAction) {
    if (document.getElementById(id)) return;
    const anchor =
      document.getElementById("ck-main") ||
      document.getElementById("m-main") ||
      document.getElementById("v2-main");
    const fallbackMain = anchor ? null : document.querySelector("main");
    const targetParent = anchor ? anchor.parentNode : fallbackMain;
    if (!targetParent) return;

    const banner = el("div", "smb-top-warn-banner");
    banner.id = id;
    banner.setAttribute("role", "status");
    banner.style.display = "flex";
    banner.style.alignItems = "center";
    banner.style.justifyContent = "space-between";
    banner.style.gap = "10px";
    banner.style.flexWrap = "wrap";
    banner.style.padding = "10px 14px";
    banner.style.margin = "8px 12px";
    banner.style.borderRadius = "8px";
    banner.style.background = "#fef3c7";
    banner.style.border = "1px solid #f59e0b";
    banner.style.color = "#92400e";
    banner.style.fontSize = "13px";
    banner.style.lineHeight = "1.5";

    const txt = el("span", "", message);
    banner.appendChild(txt);

    if (actionLabel && typeof onAction === "function") {
      const btn = el("button", "", actionLabel);
      btn.type = "button";
      btn.style.padding = "5px 12px";
      btn.style.borderRadius = "6px";
      btn.style.border = "none";
      btn.style.background = "#b45309";
      btn.style.color = "#fff";
      btn.style.cursor = "pointer";
      btn.style.fontSize = "12px";
      btn.addEventListener("click", onAction);
      banner.appendChild(btn);
    }

    if (anchor) {
      targetParent.insertBefore(banner, anchor);
    } else {
      targetParent.insertBefore(banner, targetParent.firstChild);
    }
  }

  function openMobileChangePasswordSheet(isForced) {
    const forced = isForced === true;
    const sheet = document.getElementById("m-sheet");
    const titleEl = document.getElementById("m-sheet-title");
    const bodyEl = document.getElementById("m-sheet-body");
    const footEl = document.getElementById("m-sheet-foot");
    if (!sheet || !titleEl || !bodyEl) return;

    titleEl.textContent = forced ? "首次登录安全改密" : "修改我的登录密码";
    if (footEl) footEl.classList.add("hidden");

    const wrap = el("div", "");
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "10px";

    const msgBox = el(
      "div",
      "",
      forced
        ? "当前账号使用的是初始或重置密码，为防止多人共用或密码外泄，请立即设置本人专属新密码。"
        : "请输入当前密码与新密码（至少 10 位且同时包含字母和数字），保存后立即生效。",
    );
    msgBox.style.padding = "10px 12px";
    msgBox.style.borderRadius = "8px";
    msgBox.style.background = forced ? "#fef3c7" : "#f1f5f9";
    msgBox.style.color = forced ? "#92400e" : "#334155";
    msgBox.style.fontSize = "13px";
    wrap.appendChild(msgBox);

    const form = el("form", "");
    form.style.display = "flex";
    form.style.flexDirection = "column";
    form.style.gap = "8px";

    function addPwField(labelTxt, autoComp) {
      const lbl = el("label", "");
      lbl.style.display = "flex";
      lbl.style.flexDirection = "column";
      lbl.style.gap = "4px";
      lbl.style.fontSize = "13px";
      lbl.appendChild(el("span", "", labelTxt));
      const inp = document.createElement("input");
      inp.type = "password";
      inp.required = true;
      inp.autocomplete = autoComp;
      inp.style.padding = "9px 10px";
      inp.style.borderRadius = "8px";
      inp.style.border = "1px solid #cbd5e1";
      lbl.appendChild(inp);
      form.appendChild(lbl);
      return inp;
    }

    const curInput = addPwField("当前密码", "current-password");
    const newInput = addPwField("新密码（≥10 位且包含字母和数字）", "new-password");
    const newInput2 = addPwField("确认新密码", "new-password");

    const subBtn = el("button", "m-btn-primary", "确认修改密码");
    subBtn.type = "submit";
    form.appendChild(subBtn);

    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if ((newInput.value || "") !== (newInput2.value || "")) {
        msgBox.style.background = "#fee2e2";
        msgBox.style.color = "#991b1b";
        msgBox.textContent = "两次输入的新密码不一致，请重新确认。";
        return;
      }
      subBtn.disabled = true;
      subBtn.textContent = "正在提交…";
      try {
        const resp = await fetch("/api/auth/change-password", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", "X-SMB-CSRF": "1" },
          body: JSON.stringify({
            current_password: curInput.value || "",
            new_password: newInput.value || "",
            keep_current_session: true,
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          const detail = Array.isArray(data.detail)
            ? data.detail.map((x) => (x && x.msg ? x.msg : "参数错误")).join("；")
            : data.detail || `修改密码失败（HTTP ${resp.status}）`;
          throw new Error(detail);
        }
        const pwBanner = document.getElementById("smb-must-change-pw-banner");
        if (pwBanner && pwBanner.parentNode) pwBanner.parentNode.removeChild(pwBanner);
        msgBox.style.background = "#dcfce7";
        msgBox.style.color = "#166534";
        msgBox.textContent = "密码已更新，其他设备上的旧登录会话已作废。";
        form.reset();
        subBtn.textContent = "修改成功 ✓";
      } catch (err) {
        msgBox.style.background = "#fee2e2";
        msgBox.style.color = "#991b1b";
        msgBox.textContent = err && err.message ? err.message : String(err);
        subBtn.disabled = false;
        subBtn.textContent = "确认修改密码";
      }
    });

    wrap.appendChild(form);
    bodyEl.replaceChildren(wrap);
    sheet.classList.remove("hidden");
    sheet.setAttribute("aria-hidden", "false");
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
    if (me && !me.is_demo && me.role === "sales" && !String(me.sales_rep_id || "").trim()) {
      mountTopWarningBanner(
        "smb-unbound-sales-banner",
        "当前业务员账号尚未绑定 ERP 业务员片区，业绩与门店数据将显示为空或待核。请联系老板或管理员在「账号权限」中为您绑定对应业务员姓名。",
        null,
        null,
      );
    }
    if (me && !me.is_demo && me.auth_method === "session" && me.must_change_password === true) {
      const hasMobileSheet = Boolean(document.getElementById("m-sheet"));
      mountTopWarningBanner(
        "smb-must-change-pw-banner",
        "安全提醒：当前账号仍在使用初始密码或管理员重置后的临时密码，请尽快修改为本人专属密码。",
        "立即修改密码",
        () => {
          if (hasMobileSheet) {
            openMobileChangePasswordSheet(true);
          } else {
            triggerCockpitAction("btn-auth-passwd", "change-password");
          }
        },
      );
      if (hasMobileSheet) {
        openMobileChangePasswordSheet(true);
      }
    }
    if (window.location.pathname === "/cockpit") {
      handleCockpitDeepLinkHash();
    }
  }

  document.addEventListener("DOMContentLoaded", init);
  global.SMBUnifiedNav = { init };
})(window);
