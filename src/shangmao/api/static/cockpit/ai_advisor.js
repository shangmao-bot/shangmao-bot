/* 啄客AI 参谋 · 内置确定性经营对话机器人（100% 纯 DOM API，零 innerHTML / 零内联脚本） */
(function (global) {
  "use strict";

  const ROLE_LABELS = {
    boss: "老板全局",
    admin: "系统管理员",
    finance: "财务主管",
    ops: "运营经理",
    scm: "仓配采购",
    sales: "一线业务员",
  };

  const ENGINE_BADGES = {
    deterministic: { text: "本机账本直查", cls: "zk-eng-sql" },
    llm_verified: { text: "账本直查 · 已复核", cls: "zk-eng-ai" },
    permission_denied: { text: "权限隔离拦截", cls: "zk-eng-deny" },
    offline_demo: { text: "离线演示引擎", cls: "zk-eng-demo" },
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function keepNegTogether(text) {
    return String(text == null ? "" : text).replace(/-([¥￥\d])/g, "-\u2060$1");
  }

  function currentTheme() {
    if (document.documentElement) {
      return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    }
    return "light";
  }

  function resolveBrandAsset(path) {
    if (
      global.__SMB_BRAND_URIS__ &&
      Object.prototype.hasOwnProperty.call(global.__SMB_BRAND_URIS__, path)
    ) {
      return global.__SMB_BRAND_URIS__[path];
    }
    return path;
  }

  function avatarUrl(theme) {
    const t = theme === "dark" || theme === "light" ? theme : currentTheme();
    const path =
      t === "dark"
        ? "/static/brand/logo-avatar-dark.svg"
        : "/static/brand/logo-avatar-light.svg";
    if (
      global.__SMB_BRAND_URIS__ &&
      Object.prototype.hasOwnProperty.call(global.__SMB_BRAND_URIS__, path)
    ) {
      return global.__SMB_BRAND_URIS__[path];
    }
    if (t === "dark" && global.__SMB_LOGO_AVATAR_URI__) {
      return global.__SMB_LOGO_AVATAR_URI__;
    }
    return path;
  }

  function syncThemeBrandAssets(explicitTheme) {
    const t = explicitTheme === "dark" || explicitTheme === "light" ? explicitTheme : currentTheme();
    const av = avatarUrl(t);
    if (typeof document.querySelectorAll === "function") {
      document.querySelectorAll("img[data-src-light][data-src-dark]").forEach((img) => {
        const raw = t === "dark" ? img.getAttribute("data-src-dark") : img.getAttribute("data-src-light");
        if (raw) {
          const next = resolveBrandAsset(raw);
          if (img.getAttribute("src") !== next) img.src = next;
        }
      });
      document.querySelectorAll("img.zk-fab-img, img.zk-head-av, img.zk-av-img").forEach((img) => {
        if (img.getAttribute("src") !== av) img.src = av;
      });
    }
  }

  function makeAvatarImg(cls, size) {
    const img = document.createElement("img");
    img.className = cls;
    img.src = avatarUrl();
    img.alt = "啄客AI 参谋";
    img.width = size;
    img.height = size;
    return img;
  }

  function buildQueryString(filters) {
    const q = new URLSearchParams();
    Object.entries(filters || {}).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
    });
    const s = q.toString();
    return s ? `?${s}` : "";
  }

  function nowTimeLabel() {
    try {
      return new Date().toLocaleTimeString("zh-CN", {
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      });
    } catch (_e) {
      return "";
    }
  }

  function createAdvisorController() {
    let ctx = null;
    let isOpen = false;
    let sending = false;
    let mounted = false;
    let alertCount = 0;
    let activeRole = "boss";
    let fabEl = null;
    let fabBadgeEl = null;
    let wrapEl = null;
    let msgListEl = null;
    let rolePillEl = null;
    let modePillEl = null;
    let inputEl = null;
    let sendBtnEl = null;

    function getApi() {
      return global.SMBAPI || null;
    }

    function getEffectiveRole() {
      if (ctx && typeof ctx.getRole === "function") {
        return ctx.getRole() || activeRole || "boss";
      }
      return activeRole || "boss";
    }

    function isDemoMode() {
      return Boolean(ctx && typeof ctx.isDemo === "function" && ctx.isDemo());
    }

    function isOfflineStandalone() {
      return Boolean(global.__SMB_OFFLINE_STANDALONE__);
    }

    function roleCanFinance(role) {
      return role === "boss" || role === "finance" || role === "admin";
    }

    function roleIsStaff(role) {
      return role !== "sales";
    }

    function scrollToBottom() {
      if (!msgListEl) return;
      msgListEl.scrollTop = msgListEl.scrollHeight;
    }

    function scrollRowIntoView(row) {
      if (!msgListEl || !row) return;
      if (row.offsetHeight > msgListEl.clientHeight * 0.72) {
        const topTarget = Math.max(0, row.offsetTop - msgListEl.offsetTop - 10);
        msgListEl.scrollTop = topTarget;
      } else {
        scrollToBottom();
      }
    }

    function buildStarterCards(role) {
      const canFin = roleCanFinance(role);
      const isStaff = roleIsStaff(role);
      const cards = [
        {
          title: "本期经营全貌速览",
          desc: "净销售、销退率、开单门店与头部线路一键看清",
          prompt: "本期经营全貌怎么样？净销售、订单和铺货情况如何？",
          intent: "overview",
        },
        {
          title: alertCount > 0 ? `高危预警处置雷达（${alertCount} 项）` : "高危预警处置雷达",
          desc: canFin
            ? "自动识别掉单大户、临期滞留与价格倒挂出血点"
            : "自动识别掉单大户、临期滞留与片区异动风险",
          prompt: "目前有哪些高危经营预警和出血点需要优先处置？",
          intent: "alerts",
        },
        canFin
          ? {
              title: "毛利与三因子瀑布",
              desc: "拆解销量规模、品类结构与毛利率变动贡献",
              prompt: "毛利和毛利率怎么样？对比上月三因子毛利瀑布怎么拆解？",
              intent: "margin_waterfall",
            }
          : {
              title: "畅销品与沉默门店",
              desc: "看前 3 爆品、沉默掉单重点店与铺货机会门店",
              prompt: "本期最畅销的重点商品和需要唤回的沉默门店有哪些？",
              intent: "top_products_customers",
            },
        {
          title: "营收波动归因与现场",
          desc: "对比基期净销变化，关联已核客户现场事实",
          prompt: "本期营收相比上期为什么有波动？有哪些已核实的现场原因？",
          intent: "attribution",
        },
      ];

      const chips = [
        {
          label: "今日要办清单",
          prompt: "今天有哪些今日要办决策任务需要优先跟进？",
          intent: "today_actions",
        },
        isStaff
          ? {
              label: "临期与过期死货",
              prompt: "仓库里有哪些真临期卖不完的货和过期死货需要处理？",
              intent: "inventory_expiry",
            }
          : {
              label: "查可售库存",
              prompt: "帮我看看当前商品可售库存和缺货提醒。",
              intent: "inventory_expiry",
            },
        canFin
          ? {
              label: "应收欠款与费用",
              prompt: "当前客户应收欠款、回款和期间费用投产怎么样？",
              intent: "expenses",
            }
          : {
              label: "周度业绩趋势",
              prompt: "最近几周的销售走势和开单趋势怎么样？",
              intent: "weekly",
            },
        {
          label: "接入 ERP / WorkBuddy",
          prompt: "怎么接入我自己公司的 ERP，或者怎么连 WorkBuddy 提问？",
          intent: "help",
        },
      ];

      return { cards, chips };
    }

    function triggerAction(action) {
      if (!action) return;
      if (action.kind === "ask") {
        sendQuestion(action.target, "");
        return;
      }
      if (action.kind === "tab") {
        close();
        if (ctx && typeof ctx.goTab === "function") {
          ctx.goTab(action.target || "overview");
        }
        return;
      }
      if (action.kind === "drawer_attribution") {
        if (ctx && typeof ctx.openAttribution === "function") {
          ctx.openAttribution("");
        }
        return;
      }
      if (action.kind === "drawer_mcp") {
        const aiBtn = document.getElementById("btn-ai-workbench");
        if (aiBtn && !aiBtn.classList.contains("hidden")) {
          aiBtn.click();
          return;
        }
        const demoBtn = document.getElementById("btn-tb-demo");
        if (demoBtn && !demoBtn.classList.contains("hidden")) {
          demoBtn.click();
        }
        return;
      }
      if (action.kind === "drawer_demo_guide") {
        const demoBtn = document.getElementById("btn-tb-demo");
        if (demoBtn && !demoBtn.classList.contains("hidden")) {
          demoBtn.click();
          return;
        }
        if (ctx && typeof ctx.openErpGuide === "function") {
          ctx.openErpGuide();
        }
        return;
      }
      if (action.kind === "link") {
        if (action.target === "/v2") {
          const v2Link = document.getElementById("hd-v2-link");
          if (v2Link) {
            v2Link.click();
            return;
          }
        }
        if (action.target === "/") {
          const legLink = document.getElementById("hd-legacy-link");
          if (legLink) {
            legLink.click();
            return;
          }
        }
        const api = getApi();
        const url = api && typeof api.withDemo === "function" ? api.withDemo(action.target) : action.target;
        if (url) global.location.assign(url);
      }
    }

    function renderWelcomeMessage() {
      if (!msgListEl) return;
      msgListEl.replaceChildren();
      const role = getEffectiveRole();
      const roleLbl = ROLE_LABELS[role] || role;
      const { cards, chips } = buildStarterCards(role);

      const row = el("div", "zk-msg zk-msg-bot zk-msg-welcome");
      const avWrap = el("div", "zk-msg-av");
      avWrap.appendChild(makeAvatarImg("zk-av-img", 30));
      row.appendChild(avWrap);

      const bubble = el("div", "zk-bubble zk-bubble-bot");
      const meta = el("div", "zk-b-meta");
      meta.appendChild(el("span", "zk-b-name", "啄客AI 参谋"));
      meta.appendChild(
        el(
          "span",
          isOfflineStandalone() ? "zk-b-eng zk-eng-demo" : "zk-b-eng zk-eng-sql",
          isOfflineStandalone() ? "离线体验模式" : "本机账本直查",
        ),
      );
      bubble.appendChild(meta);

      const welcomeScope = roleCanFinance(role)
        ? "所有营收、毛利、库存与预警数字"
        : "权限范围内的营收、门店、库存与预警数字";
      bubble.appendChild(
        el(
          "p",
          "zk-b-text",
          `你好，当前按【${roleLbl}】视角为你服务。${welcomeScope}均直接从本机账本精准核算（缺数据会直说“待核”，绝不瞎猜）。点下方场景立即查看，或在底部直接打字提问：`,
        ),
      );

      const grid = el("div", "zk-starter-grid");
      cards.forEach((c) => {
        const btn = el("button", "zk-starter-card");
        btn.type = "button";
        btn.appendChild(el("strong", "zk-sc-title", c.title));
        btn.appendChild(el("span", "zk-sc-desc", c.desc));
        btn.addEventListener("click", () => sendQuestion(c.prompt, c.intent));
        grid.appendChild(btn);
      });
      bubble.appendChild(grid);

      const chipRow = el("div", "zk-chip-row");
      chips.forEach((ch) => {
        const b = el("button", "zk-chip", ch.label);
        b.type = "button";
        b.addEventListener("click", () => sendQuestion(ch.prompt, ch.intent));
        chipRow.appendChild(b);
      });
      bubble.appendChild(chipRow);

      row.appendChild(bubble);
      msgListEl.appendChild(row);
    }

    function appendUserBubble(text) {
      if (!msgListEl) return;
      const row = el("div", "zk-msg zk-msg-user");
      const bubble = el("div", "zk-bubble zk-bubble-user");
      bubble.appendChild(el("p", "zk-b-text", keepNegTogether(text)));
      row.appendChild(bubble);
      msgListEl.appendChild(row);
      scrollRowIntoView(row);
    }

    function appendTypingBubble() {
      if (!msgListEl) return null;
      const row = el("div", "zk-msg zk-msg-bot zk-msg-typing");
      const avWrap = el("div", "zk-msg-av");
      avWrap.appendChild(makeAvatarImg("zk-av-img", 30));
      row.appendChild(avWrap);

      const bubble = el("div", "zk-bubble zk-bubble-bot");
      const line = el("div", "zk-typing-line");
      line.appendChild(el("span", "zk-dot"));
      line.appendChild(el("span", "zk-dot"));
      line.appendChild(el("span", "zk-dot"));
      line.appendChild(el("span", "zk-typing-txt", "啄客参谋正在实时核对原始单据…"));
      bubble.appendChild(line);
      row.appendChild(bubble);
      msgListEl.appendChild(row);
      scrollToBottom();
      return row;
    }

    function appendBotResponseBubble(data) {
      if (!msgListEl) return;
      const row = el("div", "zk-msg zk-msg-bot");
      const avWrap = el("div", "zk-msg-av");
      avWrap.appendChild(makeAvatarImg("zk-av-img", 30));
      row.appendChild(avWrap);

      const bubble = el("div", "zk-bubble zk-bubble-bot");

      // Meta row
      const meta = el("div", "zk-b-meta");
      meta.appendChild(el("span", "zk-b-intent", data.intent_label || "经营诊断"));
      const engInfo = ENGINE_BADGES[data.engine_mode] || ENGINE_BADGES.deterministic;
      meta.appendChild(el("span", `zk-b-eng ${engInfo.cls}`, engInfo.text));
      const ts = nowTimeLabel();
      if (ts) meta.appendChild(el("span", "zk-b-time", ts));
      bubble.appendChild(meta);

      // Reply paragraph
      bubble.appendChild(el("p", "zk-b-text", keepNegTogether(data.reply || "已完成数据核对。")));

      // Metrics grid
      const metrics = Array.isArray(data.metrics) ? data.metrics : [];
      if (metrics.length) {
        const mGrid = el("div", metrics.length === 3 ? "zk-kpi-grid zk-kpi-3" : "zk-kpi-grid");
        metrics.forEach((m) => {
          const card = el("div", `zk-kpi-card zk-tone-${m.tone || "neutral"}`);
          card.appendChild(el("div", "zk-kpi-lbl", m.label || ""));
          card.appendChild(el("div", "zk-kpi-val", keepNegTogether(m.value || "待核")));
          if (m.sub) card.appendChild(el("div", "zk-kpi-sub", keepNegTogether(m.sub)));
          mGrid.appendChild(card);
        });
        bubble.appendChild(mGrid);
      }

      // Bullet takeaways
      const bullets = Array.isArray(data.bullets) ? data.bullets : [];
      if (bullets.length) {
        const ul = el("ul", "zk-b-list");
        bullets.forEach((bTxt) => {
          ul.appendChild(el("li", "", keepNegTogether(bTxt)));
        });
        bubble.appendChild(ul);
      }

      // Clickable ERP receipts
      const docRefs = Array.isArray(data.doc_refs) ? data.doc_refs : [];
      if (docRefs.length) {
        const docBox = el("div", "zk-doc-box");
        docBox.appendChild(el("span", "zk-doc-lbl", "核查原单："));
        docRefs.forEach((dr) => {
          const btn = el("button", "zk-doc-pill", dr.label || dr.doc_ref);
          btn.type = "button";
          btn.addEventListener("click", () => {
            if (ctx && typeof ctx.openReceipt === "function") {
              ctx.openReceipt(dr.doc_ref);
            }
          });
          docBox.appendChild(btn);
        });
        bubble.appendChild(docBox);
      }

      // Action buttons
      const actions = Array.isArray(data.actions) ? data.actions : [];
      if (actions.length) {
        const actRow = el("div", "zk-act-row");
        actions.forEach((act) => {
          const btn = el("button", "zk-act-btn", act.label || "查看");
          btn.type = "button";
          btn.addEventListener("click", () => triggerAction(act));
          actRow.appendChild(btn);
        });
        bubble.appendChild(actRow);
      }

      // Follow-up suggestion chips
      const suggestions = Array.isArray(data.suggestions) ? data.suggestions : [];
      if (suggestions.length) {
        const sugBox = el("div", "zk-sug-box");
        sugBox.appendChild(el("span", "zk-sug-lbl", "继续追问："));
        const chipRow = el("div", "zk-chip-row");
        suggestions.forEach((sg) => {
          const b = el("button", "zk-chip", sg.label || sg.prompt);
          b.type = "button";
          b.addEventListener("click", () => sendQuestion(sg.prompt || sg.label, sg.intent || ""));
          chipRow.appendChild(b);
        });
        sugBox.appendChild(chipRow);
        bubble.appendChild(sugBox);
      }

      // Disclosure footer
      if (data.disclosure) {
        bubble.appendChild(el("div", "zk-b-disc", data.disclosure));
      }

      row.appendChild(bubble);
      msgListEl.appendChild(row);
      scrollRowIntoView(row);
    }

    function appendErrorBubble(msg) {
      if (!msgListEl) return;
      const row = el("div", "zk-msg zk-msg-bot");
      const avWrap = el("div", "zk-msg-av");
      avWrap.appendChild(makeAvatarImg("zk-av-img", 30));
      row.appendChild(avWrap);

      const bubble = el("div", "zk-bubble zk-bubble-bot zk-bubble-err");
      bubble.appendChild(el("p", "zk-b-text", `查询遇到问题：${msg}`));
      row.appendChild(bubble);
      msgListEl.appendChild(row);
      scrollRowIntoView(row);
    }

    async function sendQuestion(rawText, explicitIntent) {
      const text = String(rawText || "").trim();
      if (!text || sending) return;
      if (!isOpen) open();

      appendUserBubble(text);
      if (inputEl) {
        inputEl.value = "";
        inputEl.style.height = "";
      }

      sending = true;
      if (sendBtnEl) sendBtnEl.disabled = true;
      const typingNode = appendTypingBubble();

      try {
        const api = getApi();
        if (!api || typeof api.post !== "function") {
          throw new Error("未初始化 API 客户端");
        }
        const filters = ctx && typeof ctx.getFilters === "function" ? ctx.getFilters() : {};
        const payload = {
          message: text,
          allow_llm_polish: true,
        };
        if (explicitIntent) payload.intent = explicitIntent;
        if (isDemoMode()) {
          const role = getEffectiveRole();
          if (role === "boss" || role === "ops" || role === "finance" || role === "scm") {
            payload.demo_role_focus = role;
          }
        }
        const qs = buildQueryString(filters);
        const res = await api.post(`/api/workbench/advisor/chat${qs}`, payload);
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        appendBotResponseBubble(res);
      } catch (err) {
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        appendErrorBubble(err && err.message ? err.message : String(err));
      } finally {
        sending = false;
        if (sendBtnEl) sendBtnEl.disabled = false;
        if (inputEl) inputEl.focus();
      }
    }

    function updateHeaderBadges() {
      const role = getEffectiveRole();
      const roleLbl = ROLE_LABELS[role] || role;
      if (rolePillEl) rolePillEl.textContent = roleLbl;
      if (modePillEl) {
        if (isOfflineStandalone()) {
          modePillEl.textContent = "离线体验模式";
          modePillEl.classList.remove("hidden");
        } else {
          modePillEl.textContent = "";
          modePillEl.classList.add("hidden");
        }
      }
      if (fabBadgeEl) {
        if (alertCount > 0) {
          fabBadgeEl.textContent = alertCount > 99 ? "99+" : String(alertCount);
          fabBadgeEl.classList.remove("hidden");
        } else {
          fabBadgeEl.textContent = "";
          fabBadgeEl.classList.add("hidden");
        }
      }
    }

    function ensureMounted() {
      if (mounted || !document.body) return;
      mounted = true;

      // 1. Floating bottom-right 参谋鸟 circular mascot launcher（紧凑圆形，不遮挡卡片按钮）
      fabEl = el("button", "zk-bot-fab");
      fabEl.id = "zk-bot-fab";
      fabEl.type = "button";
      fabEl.setAttribute("aria-label", "打开啄客AI 参谋对话窗口");
      fabEl.setAttribute("aria-expanded", "false");
      fabEl.title = "啄客AI 参谋 · 点击问经营、查原单";

      const fabAv = el("span", "zk-fab-av");
      fabAv.appendChild(makeAvatarImg("zk-fab-img", 44));
      fabEl.appendChild(fabAv);

      fabBadgeEl = el("span", "zk-fab-badge hidden");
      fabEl.appendChild(fabBadgeEl);

      fabEl.addEventListener("click", () => {
        if (isOpen) {
          close();
        } else {
          open();
        }
      });
      document.body.appendChild(fabEl);

      // 2. Slide-over Bot Chat Panel
      wrapEl = el("aside", "zk-advisor-wrap hidden");
      wrapEl.id = "zk-advisor-panel";
      wrapEl.setAttribute("role", "dialog");
      wrapEl.setAttribute("aria-label", "啄客AI 参谋对话窗口");
      wrapEl.setAttribute("aria-hidden", "true");

      const backdrop = el("div", "zk-advisor-backdrop");
      backdrop.addEventListener("click", close);
      wrapEl.appendChild(backdrop);

      const panel = el("div", "zk-advisor-panel");

      // Header
      const head = el("header", "zk-advisor-head");
      const headLeft = el("div", "zk-head-left");
      headLeft.appendChild(makeAvatarImg("zk-head-av", 36));
      const headInfo = el("div", "zk-head-info");
      const titleRow = el("div", "zk-head-title-row");
      titleRow.appendChild(el("h3", "zk-head-title", "啄客AI 参谋"));
      rolePillEl = el("span", "zk-head-role", "老板全局");
      titleRow.appendChild(rolePillEl);
      headInfo.appendChild(titleRow);
      modePillEl = el("div", "zk-head-sub hidden", "");
      headInfo.appendChild(modePillEl);
      headLeft.appendChild(headInfo);
      head.appendChild(headLeft);

      const headOps = el("div", "zk-head-ops");
      const clearBtn = el("button", "zk-head-btn", "新对话");
      clearBtn.id = "zk-advisor-reset";
      clearBtn.type = "button";
      clearBtn.title = "清空当前对话重新提问";
      clearBtn.addEventListener("click", renderWelcomeMessage);
      headOps.appendChild(clearBtn);

      const closeBtn = el("button", "zk-head-x", "×");
      closeBtn.id = "zk-advisor-close";
      closeBtn.type = "button";
      closeBtn.setAttribute("aria-label", "关闭啄客AI 参谋");
      closeBtn.addEventListener("click", close);
      headOps.appendChild(closeBtn);
      head.appendChild(headOps);
      panel.appendChild(head);

      // Messages scroll list
      msgListEl = el("div", "zk-advisor-msgs");
      msgListEl.id = "zk-advisor-msgs";
      msgListEl.setAttribute("aria-live", "polite");
      panel.appendChild(msgListEl);

      // Composer footer
      const foot = el("form", "zk-advisor-foot");
      foot.id = "zk-advisor-form";

      const inputRow = el("div", "zk-input-row");
      inputEl = document.createElement("textarea");
      inputEl.id = "zk-advisor-input";
      inputEl.className = "zk-input";
      inputEl.rows = 1;
      inputEl.maxLength = 600;
      inputEl.placeholder = "问我：卖了多少？大客户掉单？临期死货？";
      inputEl.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" && !ev.shiftKey) {
          ev.preventDefault();
          sendQuestion(inputEl.value, "");
        }
      });
      inputEl.addEventListener("input", () => {
        inputEl.style.height = "auto";
        inputEl.style.height = `${Math.min(108, inputEl.scrollHeight)}px`;
      });
      inputRow.appendChild(inputEl);

      sendBtnEl = el("button", "zk-send-btn", "发送");
      sendBtnEl.id = "zk-advisor-send";
      sendBtnEl.type = "submit";
      inputRow.appendChild(sendBtnEl);
      foot.appendChild(inputRow);

      foot.addEventListener("submit", (ev) => {
        ev.preventDefault();
        sendQuestion(inputEl ? inputEl.value : "", "");
      });

      const footMeta = el("div", "zk-foot-meta");
      footMeta.appendChild(
        el("span", "", "数字直查本机账本 · 缺数直说待核"),
      );
      const mcpShortcut = el(
        "button",
        "zk-foot-link",
        isDemoMode() ? "接入自有 ERP 指南" : "连接 WorkBuddy 助手",
      );
      mcpShortcut.id = "zk-advisor-mcp-link";
      mcpShortcut.type = "button";
      mcpShortcut.addEventListener("click", () => {
        const aiBtn = document.getElementById("btn-ai-workbench");
        if (aiBtn && !aiBtn.classList.contains("hidden")) {
          aiBtn.click();
        } else {
          triggerAction({ kind: "drawer_demo_guide", target: "demo" });
        }
      });
      footMeta.appendChild(mcpShortcut);
      foot.appendChild(footMeta);

      panel.appendChild(foot);
      wrapEl.appendChild(panel);
      document.body.appendChild(wrapEl);

      document.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape" && isOpen) close();
      });

      updateHeaderBadges();
      renderWelcomeMessage();
      syncThemeBrandAssets();
    }

    function open() {
      ensureMounted();
      isOpen = true;
      updateHeaderBadges();
      if (wrapEl) {
        wrapEl.classList.remove("hidden");
        wrapEl.setAttribute("aria-hidden", "false");
      }
      if (fabEl) {
        fabEl.classList.add("is-open");
        fabEl.setAttribute("aria-expanded", "true");
      }
      const mcpLink = document.getElementById("zk-advisor-mcp-link");
      if (mcpLink) {
        const aiBtn = document.getElementById("btn-ai-workbench");
        const hasMcp = Boolean(aiBtn && !aiBtn.classList.contains("hidden"));
        mcpLink.textContent = hasMcp ? "连接 WorkBuddy 助手" : "接入自有 ERP 指南";
      }
      if (inputEl) {
        setTimeout(() => {
          if (inputEl) inputEl.focus();
        }, 60);
      }
    }

    function close() {
      isOpen = false;
      if (wrapEl) {
        wrapEl.classList.add("hidden");
        wrapEl.setAttribute("aria-hidden", "true");
      }
      if (fabEl) {
        fabEl.classList.remove("is-open");
        fabEl.setAttribute("aria-expanded", "false");
      }
    }

    function init(options) {
      ctx = options || {};
      activeRole = getEffectiveRole();
      ensureMounted();
      updateHeaderBadges();
      renderWelcomeMessage();
      syncThemeBrandAssets();
    }

    function syncAlertBadge(count) {
      alertCount = Math.max(0, Number(count) || 0);
      updateHeaderBadges();
      if (msgListEl && msgListEl.children.length === 1 && msgListEl.firstChild && msgListEl.firstChild.classList.contains("zk-msg-welcome")) {
        renderWelcomeMessage();
      }
    }

    function syncRole(role) {
      const nextRole = role ? String(role) : activeRole;
      const changed = nextRole !== activeRole;
      activeRole = nextRole;
      updateHeaderBadges();
      // 切换演示岗位时立即清空上一岗位历史对话，杜绝旧视角毛利卡片残留在面板中
      if (
        msgListEl &&
        (changed ||
          (msgListEl.children.length === 1 &&
            msgListEl.firstChild &&
            msgListEl.firstChild.classList.contains("zk-msg-welcome")))
      ) {
        renderWelcomeMessage();
      }
    }

    return {
      init,
      open,
      close,
      ask: sendQuestion,
      syncAlertBadge,
      syncRole,
      syncTheme: syncThemeBrandAssets,
    };
  }

  global.SMBAIAdvisor = createAdvisorController();

  if (typeof MutationObserver !== "undefined" && document.documentElement) {
    const themeObs = new MutationObserver(() => syncThemeBrandAssets());
    themeObs.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"],
    });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => syncThemeBrandAssets());
  } else {
    syncThemeBrandAssets();
  }
})(window);
