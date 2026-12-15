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
    cloud_expert_pending: { text: "云端专家研判中…", cls: "zk-eng-cloud" },
    cloud_expert_verified: { text: "新经销专家智囊", cls: "zk-eng-cloud" },
    byok_verified: { text: "自有大模型", cls: "zk-eng-byok" },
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
    let selectedRoleLens = "";
    let fabEl = null;
    let fabBadgeEl = null;
    let wrapEl = null;
    let msgListEl = null;
    let rolePillEl = null;
    let modePillEl = null;
    let lensBarEl = null;
    let cloudBarEl = null;
    let cloudModalEl = null;
    let cloudStatus = null;
    let selectedChannel = "auto";
    let lastTurnIntent = "";
    let lastTurnTs = 0;
    let lastTurnScope = null;
    let activePollSeq = 0;
    let activeReqSeq = 0;
    let inputEl = null;
    let sendBtnEl = null;

    const PRIMARY_LENSES = [
      { id: "boss", label: "老板全局" },
      { id: "finance", label: "财务底线" },
      { id: "sales", label: "一线销售" },
    ];

    function getApi() {
      return global.SMBAPI || null;
    }

    function getEffectiveRole() {
      if (ctx && typeof ctx.getRole === "function") {
        return ctx.getRole() || activeRole || "boss";
      }
      return activeRole || "boss";
    }

    function canSwitchRoleLens() {
      const baseRole = getEffectiveRole();
      return isDemoMode() || baseRole === "boss" || baseRole === "admin";
    }

    function getActiveLensRole() {
      const baseRole = getEffectiveRole();
      if (canSwitchRoleLens() && selectedRoleLens) {
        return selectedRoleLens;
      }
      return baseRole;
    }

    function renderLensBar() {
      if (!lensBarEl) return;
      if (!canSwitchRoleLens()) {
        lensBarEl.classList.add("hidden");
        lensBarEl.replaceChildren();
        return;
      }
      lensBarEl.classList.remove("hidden");
      lensBarEl.replaceChildren();
      lensBarEl.appendChild(el("span", "zk-lens-lbl", "角色视角："));
      const curLens = getActiveLensRole();
      PRIMARY_LENSES.forEach((item) => {
        const isCurrent =
          curLens === item.id || (item.id === "boss" && curLens === "admin");
        const btn = el(
          "button",
          `zk-lens-btn${isCurrent ? " is-active" : ""}`,
          item.label,
        );
        btn.type = "button";
        btn.setAttribute("data-lens", item.id);
        btn.addEventListener("click", () => {
          if (selectedRoleLens === item.id) return;
          selectedRoleLens = item.id;
          updateHeaderBadges();
          renderWelcomeMessage();
        });
        lensBarEl.appendChild(btn);
      });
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
          title: "这段时间生意怎么样",
          desc: "销售额、退货率、开单门店和主力片区一眼看清",
          prompt: "这段时间生意怎么样？销售额、订单和铺货情况如何？",
          intent: "overview",
        },
        {
          title: alertCount > 0 ? `现在最要紧的风险（${alertCount} 项）` : "现在最要紧的风险",
          desc: canFin
            ? "先抓掉单大客户、快过期压货和卖亏本的单"
            : "先抓掉单大客户、快过期压货和片区异动",
          prompt: "现在最要紧的风险有哪些，哪几件要先处理？",
          intent: "alerts",
        },
        canFin
          ? {
              title: "赚了多少毛利、差在哪",
              desc: "看清是卖少了、品项变了还是毛利率降了",
              prompt: "这段时间赚了多少毛利、毛利率怎么样？对比上月差在哪？",
              intent: "margin_waterfall",
            }
          : {
              title: "哪些品好卖、哪些老店停了",
              desc: "看前 3 畅销品、停购重点老店和可扩品门店",
              prompt: "最近哪些商品最好卖，哪些重点老店停购了需要回访？",
              intent: "top_products_customers",
            },
        {
          title: "生意为什么涨跌",
          desc: "对比上期多卖还是少卖了，结合一线核实原因",
          prompt: "这段时间生意相比上期为什么涨跌？一线核实到哪些原因？",
          intent: "attribution",
        },
      ];

      const chips = [
        {
          label: "今天先办哪几件事",
          prompt: "今天先办哪几件事最要紧？",
          intent: "today_actions",
        },
        isStaff
          ? {
              label: "查快过期的货",
              prompt: "仓库里有哪些快过期卖不完的货和过期死货需要处理？",
              intent: "inventory_expiry",
            }
          : {
              label: "查可卖库存",
              prompt: "帮我看看现在商品可卖库存和缺货提醒。",
              intent: "inventory_expiry",
            },
        canFin
          ? {
              label: "看欠款和费用",
              prompt: "现在客户欠款、回款和费用花了多少？",
              intent: "expenses",
            }
          : {
              label: "看最近几周走势",
              prompt: "最近几周的销售走势和开单趋势怎么样？",
              intent: "weekly",
            },
        {
          label: "老店为什么不拿货了",
          prompt: "帮我查查最近停购的老店，看看是压货没消化、账期卡住，还是业务员因为欠款高不敢供货？",
          intent: "growth_meta_diagnosis",
        },
        {
          label: "怎么接公司 ERP / 电脑助手",
          prompt: "怎么接入我自己公司的 ERP，或者怎么连电脑 AI 助手提问？",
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
        if (
          action.target === "/v2?tab=evolution" &&
          global.location &&
          global.location.pathname === "/v2" &&
          ctx &&
          typeof ctx.goTab === "function"
        ) {
          close();
          ctx.goTab("evolution");
          return;
        }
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

    function cleanPlainLine(rawLine) {
      let s = String(rawLine || "").trim();
      s = s.replace(/^\s*(?:[*•]\s+|-(?!\s*[\d¥￥])\s+)/, "");
      s = s.replace(/\*\*([^*]+)\*\*/g, "$1");
      return s;
    }

    function renderWelcomeMessage() {
      if (!msgListEl) return;
      lastTurnIntent = "";
      lastTurnTs = 0;
      lastTurnScope = null;
      activeReqSeq += 1;
      activePollSeq += 1;
      sending = false;
      if (sendBtnEl) sendBtnEl.disabled = false;
      msgListEl.replaceChildren();
      const role = getActiveLensRole();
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
        ? "所有销售额、毛利、库存和预警数字"
        : "你权限范围内的销售额、门店、库存和预警数字";
      bubble.appendChild(
        el(
          "p",
          "zk-b-text",
          `你好，现在按【${roleLbl}】视角帮你看账。${welcomeScope}都直接查本机真实账本，缺数据会直说“待核”，绝不瞎猜。直接点下面问题，或在底部打字问我就行：`,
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
      line.appendChild(el("span", "zk-typing-txt", "正在翻查公司账本原单…"));
      bubble.appendChild(line);
      row.appendChild(bubble);
      msgListEl.appendChild(row);
      scrollToBottom();
      return row;
    }

    function buildDiagnosisFeedbackBar(data) {
      const box = el("div", "zk-fb-bar");
      const snapId = data.diagnosis_snapshot_id ? String(data.diagnosis_snapshot_id) : "";
      const readOnly = isDemoMode() || isOfflineStandalone() || !snapId;

      const head = el("div", "zk-fb-head");
      head.appendChild(el("span", "zk-fb-title", "核实完了顺手点一下"));
      head.appendChild(
        el(
          "span",
          readOnly ? "zk-fb-tag zk-fb-tag-ro" : "zk-fb-tag",
          readOnly ? "仅展示" : "帮系统越用越准",
        ),
      );
      box.appendChild(head);

      const btnRow = el("div", "zk-fb-btns");
      const btnAdopt = el("button", "zk-fb-btn zk-fb-adopt", "采纳执行");
      const btnReclass = el("button", "zk-fb-btn zk-fb-reclass", "改判填因");
      const btnDismiss = el("button", "zk-fb-btn zk-fb-dismiss", "先忽略");
      [btnAdopt, btnReclass, btnDismiss].forEach((b) => {
        b.type = "button";
        if (readOnly) b.disabled = true;
      });
      btnRow.appendChild(btnAdopt);
      btnRow.appendChild(btnReclass);
      btnRow.appendChild(btnDismiss);
      box.appendChild(btnRow);

      if (readOnly) {
        box.classList.add("zk-fb-readonly");
        box.appendChild(
          el(
            "div",
            "zk-fb-hint",
            isDemoMode() || isOfflineStandalone()
              ? "演示模式只读，登录正式账本后可反馈本次判断。"
              : "当前是只读模式，或者还没查到具体门店，暂时不能点反馈。",
          ),
        );
        return box;
      }

      const formHost = el("div", "zk-fb-form-host hidden");
      const errNode = el("div", "zk-fb-err hidden");
      const stateNode = el("div", "zk-fb-done hidden");
      box.appendChild(formHost);
      box.appendChild(errNode);
      box.appendChild(stateNode);

      let submitting = false;

      function setError(msg) {
        if (!msg) {
          errNode.textContent = "";
          errNode.classList.add("hidden");
        } else {
          errNode.textContent = String(msg);
          errNode.classList.remove("hidden");
        }
      }

      function setButtonsBusy(busy) {
        submitting = busy;
        btnAdopt.disabled = busy;
        btnReclass.disabled = busy;
        btnDismiss.disabled = busy;
      }

      async function submitFeedback(decision, actualStage, actualReason) {
        if (submitting) return;
        const api = getApi();
        if (!api || typeof api.post !== "function") {
          setError("未初始化 API 客户端");
          return;
        }
        setError("");
        setButtonsBusy(true);
        try {
          const payload = {
            snapshot_id: snapId,
            decision,
            actual_fault_stage: actualStage || "",
            actual_reason: actualReason || "",
          };
          await api.post("/api/v2/diagnosis/feedback", payload);
          btnRow.classList.add("hidden");
          formHost.replaceChildren();
          formHost.classList.add("hidden");
          const doneMsg =
            decision === "adopted"
              ? "已记录采纳。观察期账本到齐后，再核对门店是否恢复拿货。"
              : decision === "reclassified"
                ? `已记下你的修正（实际原因：${actualStage}）· 同类情况多起来后，系统会提醒老板补一条新排查规则。`
                : "已记录本次忽略。";
          stateNode.textContent = doneMsg;
          stateNode.classList.remove("hidden");
          scrollToBottom();
        } catch (err) {
          setButtonsBusy(false);
          setError(err && err.message ? err.message : String(err));
        }
      }

      function openInlineForm(mode) {
        setError("");
        formHost.replaceChildren();
        const form = el("div", "zk-fb-form");
        let stageInp = null;
        if (mode === "reclassified") {
          const stageLbl = el("label", "zk-fb-lbl", "实际原因（直接写中文就行）");
          stageInp = document.createElement("input");
          stageInp.type = "text";
          stageInp.className = "zk-fb-input";
          stageInp.maxLength = 80;
          stageInp.placeholder = "如：市政修路封门 / 竞品买断冰柜";
          stageLbl.appendChild(stageInp);
          form.appendChild(stageLbl);
        }

        const reasonLbl = el(
          "label",
          "zk-fb-lbl",
          mode === "reclassified" ? "现场核实情况" : "忽略原因",
        );
        const reasonInp = document.createElement("input");
        reasonInp.type = "text";
        reasonInp.className = "zk-fb-input";
        reasonInp.maxLength = 240;
        reasonInp.placeholder =
          mode === "reclassified"
            ? "简单写清现场核实到的情况"
            : "如：老板已电话确认月底集中提货";
        reasonLbl.appendChild(reasonInp);
        form.appendChild(reasonLbl);

        const ops = el("div", "zk-fb-form-ops");
        const submitBtn = el(
          "button",
          "zk-fb-submit",
          mode === "reclassified" ? "提交改判" : "确认忽略",
        );
        submitBtn.type = "button";
        submitBtn.addEventListener("click", () => {
          const stVal = stageInp ? stageInp.value.trim() : "";
          const rsVal = reasonInp.value.trim();
          if (mode === "reclassified" && (!stVal || !rsVal)) {
            setError("改判时请同时写清实际原因和现场核实情况。");
            return;
          }
          if (mode === "dismissed" && !rsVal) {
            setError("请简述忽略原因，禁止空白提交。");
            return;
          }
          submitFeedback(mode, stVal, rsVal);
        });

        const cancelBtn = el("button", "zk-fb-cancel", "取消");
        cancelBtn.type = "button";
        cancelBtn.addEventListener("click", () => {
          setError("");
          formHost.replaceChildren();
          formHost.classList.add("hidden");
        });

        ops.appendChild(submitBtn);
        ops.appendChild(cancelBtn);
        form.appendChild(ops);
        formHost.appendChild(form);
        formHost.classList.remove("hidden");
        if (stageInp) stageInp.focus();
        else reasonInp.focus();
        scrollToBottom();
      }

      btnAdopt.addEventListener("click", () => {
        submitFeedback("adopted", "", "工作台一键采纳执行");
      });
      btnReclass.addEventListener("click", () => openInlineForm("reclassified"));
      btnDismiss.addEventListener("click", () => openInlineForm("dismissed"));

      return box;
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
      if (data.role_title) {
        meta.appendChild(el("span", "zk-b-role", data.role_title));
      }
      const engInfo = ENGINE_BADGES[data.engine_mode] || ENGINE_BADGES.deterministic;
      let engText = engInfo.text;
      if (data.cloud_cache_hit) {
        engText = "同账期秒回";
      } else if (data.engine_mode === "cloud_expert_pending") {
        engText =
          data.cloud_actual_tier === "standard"
            ? "资深专家研判中…"
            : "专家团会诊中…";
      } else if (data.engine_mode === "cloud_expert_verified") {
        engText =
          data.cloud_actual_tier === "expert"
            ? "专家团"
            : data.cloud_actual_tier === "economy"
              ? "专家"
              : "资深专家";
      } else if (typeof data.cloud_credits_charged === "number" && data.cloud_credits_charged > 0) {
        engText = "本机账本直答";
      }
      meta.appendChild(el("span", `zk-b-eng ${engInfo.cls}`, engText));
      const ts = nowTimeLabel();
      if (ts) meta.appendChild(el("span", "zk-b-time", ts));
      bubble.appendChild(meta);

      // Reply paragraph (P2-5 修复：多行云端结论拆为加粗首行结论 + 分条判断，告别流水账)
      const replyLines = String(data.reply || "已完成数据核对。")
        .split(/\r?\n+/)
        .map((ln) => cleanPlainLine(ln))
        .filter(Boolean);
      if (replyLines.length <= 1) {
        bubble.appendChild(
          el("p", "zk-b-text", keepNegTogether(replyLines[0] || "已完成数据核对。")),
        );
      } else {
        const leadP = el("p", "zk-b-text zk-b-lead");
        leadP.appendChild(el("strong", "", keepNegTogether(replyLines[0])));
        bubble.appendChild(leadP);
        const claimUl = el("ul", "zk-b-list zk-b-claims");
        replyLines.slice(1).forEach((ln) => {
          claimUl.appendChild(el("li", "", keepNegTogether(ln)));
        });
        bubble.appendChild(claimUl);
      }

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
          ul.appendChild(el("li", "", keepNegTogether(cleanPlainLine(bTxt))));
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
          b.addEventListener("click", () =>
            sendQuestion(sg.prompt || sg.label, sg.intent || "", sg.followup_focus || ""),
          );
          chipRow.appendChild(b);
        });
        sugBox.appendChild(chipRow);
        bubble.appendChild(sugBox);
      }

      // 3-state feedback bar for growth_meta_diagnosis (100% pure DOM API, zero innerHTML)
      if (data.intent === "growth_meta_diagnosis") {
        bubble.appendChild(buildDiagnosisFeedbackBar(data));
      }

      // Company-owned judgment KB context only (hide industry methodology framing cards from UI)
      const kbItems = (Array.isArray(data.judgment_context) ? data.judgment_context : []).filter(
        (it) => it && it.kind !== "industry_framing",
      );
      if (kbItems.length) {
        const kbBox = el("div", "zk-kb-box");
        const kbHead = el("div", "zk-kb-head");
        kbHead.appendChild(el("span", "zk-kb-title", "公司判断依据"));
        if (data.role_title) {
          kbHead.appendChild(el("span", "zk-kb-role-tag", data.role_title));
        }
        kbBox.appendChild(kbHead);
        if (data.role_stance) {
          kbBox.appendChild(el("div", "zk-kb-stance", `立场：${data.role_stance}`));
        }
        kbItems.forEach((it) => {
          const itemEl = el(
            "div",
            `zk-kb-item${it.conflict_flag ? " is-conflict" : ""}`,
          );
          const itemTop = el("div", "zk-kb-item-top");
          const badgeTxt = it.conflict_flag
            ? "触碰公司红线"
            : it.authority_label || "判断参考";
          itemTop.appendChild(
            el(
              "span",
              `zk-kb-badge${it.conflict_flag ? " is-conflict" : ""}`,
              badgeTxt,
            ),
          );
          itemTop.appendChild(el("span", "zk-kb-item-title", it.title || ""));
          itemEl.appendChild(itemTop);
          if (it.summary) {
            itemEl.appendChild(el("div", "zk-kb-item-sum", keepNegTogether(it.summary)));
          }
          kbBox.appendChild(itemEl);
        });
        bubble.appendChild(kbBox);
      }

      // Disclosure footer
      if (data.disclosure) {
        bubble.appendChild(el("div", "zk-b-disc", data.disclosure));
      }

      // Cloud confirmation bar / exhausted / activation CTA (100% pure DOM)
      if (data.cloud_cta && data.cloud_cta.kind) {
        const cta = data.cloud_cta;
        const isConfirmKind =
          cta.kind === "confirm_cloud_diagnosis" ||
          cta.kind === "tariff_changed" ||
          cta.kind === "team_expert_busy";
        const ctaBox = el("div", `zk-cloud-cta${isConfirmKind ? " zk-cloud-confirm" : ""}`);
        ctaBox.appendChild(
          el("div", "zk-cloud-cta-msg", cta.message || "开通或充值专家智囊团以获得行业深度诊断"),
        );
        const ctaBtns = el("div", "zk-cloud-cta-btns");
        if (isConfirmKind) {
          const statusNote = el("div", "zk-confirm-note hidden");
          const actionBtns = [];

          if (cta.expert_confirm_token) {
            const expBtn = el(
              "button",
              `zk-cloud-cta-btn${cta.reason === "daily_auto_cap_reached" ? "" : " is-primary"}`,
              "请专家团会诊",
            );
            expBtn.type = "button";
            expBtn.setAttribute("data-confirm-tier", "expert");
            expBtn.addEventListener("click", () => {
              if (sending) return;
              actionBtns.forEach((b) => {
                b.disabled = true;
              });
              sendConfirmedCloudDiagnosis(cta, "expert", statusNote, actionBtns);
            });
            actionBtns.push(expBtn);
            ctaBtns.appendChild(expBtn);
          }

          if (cta.standard_confirm_token) {
            const stdPrimary = !cta.expert_confirm_token || cta.reason === "daily_auto_cap_reached";
            const stdBtn = el(
              "button",
              `zk-cloud-cta-btn${stdPrimary ? " is-primary" : ""}`,
              "请资深专家分析",
            );
            stdBtn.type = "button";
            stdBtn.setAttribute("data-confirm-tier", "standard");
            stdBtn.addEventListener("click", () => {
              if (sending) return;
              actionBtns.forEach((b) => {
                b.disabled = true;
              });
              sendConfirmedCloudDiagnosis(cta, "standard", statusNote, actionBtns);
            });
            actionBtns.push(stdBtn);
            ctaBtns.appendChild(stdBtn);
          }

          const freeBtn = el("button", "zk-cloud-cta-btn zk-confirm-dismiss", "看本机数字就够");
          freeBtn.type = "button";
          freeBtn.setAttribute("data-confirm-tier", "local");
          freeBtn.addEventListener("click", () => {
            actionBtns.forEach((b) => {
              b.disabled = true;
            });
            ctaBtns.classList.add("hidden");
            statusNote.textContent = "已选择仅看本机账本数字。";
            statusNote.classList.remove("hidden");
          });
          actionBtns.push(freeBtn);
          ctaBtns.appendChild(freeBtn);
          ctaBox.appendChild(ctaBtns);
          ctaBox.appendChild(statusNote);
        } else {
          if (cta.kind === "client_assets_stale") {
            const reloadBtn = el("button", "zk-cloud-cta-btn is-primary", "立即刷新加载新版页面");
            reloadBtn.type = "button";
            reloadBtn.addEventListener("click", () => {
              const api = getApi();
              if (api && typeof api.handleStaleAssets === "function") {
                api.handleStaleAssets(cta.expected_build || "", true);
              } else if (global.location) {
                global.location.reload();
              }
            });
            ctaBtns.appendChild(reloadBtn);
          } else if (cta.kind === "credits_exhausted") {
            const topupBtn = el("button", "zk-cloud-cta-btn is-primary", "输入充值码继续使用专家智囊");
            topupBtn.type = "button";
            topupBtn.addEventListener("click", () => openCloudModal("cloud"));
            const byokBtn = el("button", "zk-cloud-cta-btn", "免费接入自己的大模型");
            byokBtn.type = "button";
            byokBtn.addEventListener("click", () => openCloudModal("byok"));
            ctaBtns.appendChild(topupBtn);
            ctaBtns.appendChild(byokBtn);
          } else {
            const openBtn = el("button", "zk-cloud-cta-btn is-primary", "查看专家智囊团设置");
            openBtn.type = "button";
            openBtn.addEventListener("click", () => openCloudModal("cloud"));
            ctaBtns.appendChild(openBtn);
          }
          ctaBox.appendChild(ctaBtns);
        }
        bubble.appendChild(ctaBox);
      }

      row.appendChild(bubble);
      msgListEl.appendChild(row);
      scrollRowIntoView(row);
      return row;
    }

    function resolveTariffs(status) {
      const pol =
        status && status.billing_policy && typeof status.billing_policy === "object"
          ? status.billing_policy
          : null;
      const raw =
        pol ||
        (status && status.tariffs && typeof status.tariffs === "object" && status.tariffs) ||
        (status &&
          status.wallet &&
          status.wallet.tariff &&
          typeof status.wallet.tariff === "object" &&
          status.wallet.tariff) ||
        {};
      const std =
        typeof raw.standard === "number" && Number.isFinite(raw.standard) && raw.standard > 0
          ? Math.round(raw.standard)
          : 20;
      const exp =
        typeof raw.expert === "number" && Number.isFinite(raw.expert) && raw.expert > 0
          ? Math.round(raw.expert)
          : 50;
      const eco =
        typeof raw.economy === "number" && Number.isFinite(raw.economy) && raw.economy >= 0
          ? Math.round(raw.economy)
          : 5;
      const dailyAutoCap =
        typeof raw.per_user_daily_auto_standard_cap === "number" &&
        Number.isFinite(raw.per_user_daily_auto_standard_cap) &&
        raw.per_user_daily_auto_standard_cap >= 0
          ? Math.round(raw.per_user_daily_auto_standard_cap)
          : 60;
      const configVersion =
        pol && typeof pol.config_version === "number" && pol.config_version >= 1
          ? Math.round(pol.config_version)
          : 1;
      return { standard: std, expert: exp, economy: eco, dailyAutoCap, configVersion };
    }

    function renderCloudBar() {
      if (!cloudBarEl) return;
      cloudBarEl.replaceChildren();
      if (isDemoMode() || isOfflineStandalone() || !cloudStatus) {
        cloudBarEl.classList.add("hidden");
        return;
      }
      const canManage =
        cloudStatus.can_manage !== undefined
          ? Boolean(cloudStatus.can_manage)
          : cloudStatus.eligible_for_cloud === undefined;
      const eligible = cloudStatus.eligible_for_cloud !== false;
      if (!eligible && !canManage) {
        cloudBarEl.classList.add("hidden");
        return;
      }

      if (!cloudStatus.activated) {
        if (cloudStatus.byok_enabled) {
          cloudBarEl.classList.remove("hidden");
          const bar = el("div", "zk-cloud-active-bar");
          const labelBtn = el("button", "zk-cloud-bal", "自有大模型已启用");
          labelBtn.type = "button";
          if (canManage) {
            labelBtn.title = "点击管理自有大模型或激活云端智囊团";
            labelBtn.addEventListener("click", () => openCloudModal("byok"));
          } else {
            labelBtn.disabled = true;
          }
          bar.appendChild(labelBtn);
          const modes = [];
          if (eligible) modes.push({ id: "byok", label: "自有模型" });
          modes.push({ id: "local", label: "本机直查" });
          if (!modes.some((m) => m.id === selectedChannel)) {
            selectedChannel = eligible ? "byok" : "local";
          }
          const modeGroup = el("div", "zk-cloud-modes");
          modes.forEach((m) => {
            const b = el("button", `zk-cloud-mode-btn${selectedChannel === m.id ? " is-active" : ""}`, m.label);
            b.type = "button";
            b.addEventListener("click", () => {
              selectedChannel = m.id;
              renderCloudBar();
            });
            modeGroup.appendChild(b);
          });
          bar.appendChild(modeGroup);
          if (canManage) {
            const setBtn = el("button", "zk-cloud-btn", "设置/领码");
            setBtn.type = "button";
            setBtn.addEventListener("click", () => openCloudModal("byok"));
            bar.appendChild(setBtn);
          }
          cloudBarEl.appendChild(bar);
          return;
        }
        if (!canManage) {
          cloudBarEl.classList.add("hidden");
          return;
        }
        cloudBarEl.classList.remove("hidden");
        const promo = cloudStatus.promo || {};
        const banner = el("div", "zk-cloud-promo");
        const txt = el("div", "zk-cloud-promo-txt");
        txt.appendChild(
          el("div", "zk-cloud-promo-title", promo.promo_headline || "加微信免费领 2,000 积分 · 开通专家智囊团"),
        );
        txt.appendChild(
          el("div", "zk-cloud-promo-sub", "含新经销行业知识库 + 专家智囊深度诊断，用完可充值或接入自有模型"),
        );
        banner.appendChild(txt);
        const ops = el("div", "zk-cloud-promo-ops");
        const actBtn = el("button", "zk-cloud-btn is-primary", "领码激活");
        actBtn.id = "zk-cloud-activate-open";
        actBtn.type = "button";
        actBtn.addEventListener("click", () => openCloudModal("cloud"));
        ops.appendChild(actBtn);
        const byokBtn = el("button", "zk-cloud-btn", "自有模型");
        byokBtn.type = "button";
        byokBtn.addEventListener("click", () => openCloudModal("byok"));
        ops.appendChild(byokBtn);
        banner.appendChild(ops);
        cloudBarEl.appendChild(banner);
        return;
      }

      cloudBarEl.classList.remove("hidden");
      const bar = el("div", "zk-cloud-active-bar");
      const tariffs = resolveTariffs(cloudStatus);
      const bal = cloudStatus.wallet && typeof cloudStatus.wallet.balance_credits === "number"
        ? cloudStatus.wallet.balance_credits
        : null;
      const balBtn = el(
        "button",
        `zk-cloud-bal${bal !== null && bal < tariffs.standard ? " is-low" : ""}`,
        bal !== null ? `专家积分 ${bal}` : "专家智囊已激活",
      );
      balBtn.id = "zk-cloud-balance-btn";
      balBtn.type = "button";
      balBtn.title = canManage
        ? "点击充值积分、切换自有大模型或调整隐私授权"
        : "点击查看积分与通道说明（仅老板/管理员可修改设置）";
      balBtn.addEventListener("click", () => openCloudModal("cloud"));
      bar.appendChild(balBtn);

      const modes = [];
      if (eligible) {
        if (cloudStatus.cloud_enabled) {
          modes.push(
            { id: "auto", label: "智能匹配" },
            { id: "cloud_expert", label: "专家团" },
            { id: "cloud_standard", label: "资深专家" },
          );
        }
        modes.push({ id: "local", label: "本机直查" });
        if (cloudStatus.byok_enabled) {
          modes.push({ id: "byok", label: "自有模型" });
        }
      } else {
        modes.push({ id: "local", label: "本机直查" });
      }
      if (!modes.some((m) => m.id === selectedChannel)) {
        selectedChannel = cloudStatus.cloud_enabled && eligible
          ? "auto"
          : (cloudStatus.byok_enabled && eligible ? "byok" : "local");
      }
      const modeGroup = el("div", "zk-cloud-modes");
      modes.forEach((m) => {
        const b = el("button", `zk-cloud-mode-btn${selectedChannel === m.id ? " is-active" : ""}`, m.label);
        b.type = "button";
        b.addEventListener("click", () => {
          selectedChannel = m.id;
          renderCloudBar();
        });
        modeGroup.appendChild(b);
      });
      bar.appendChild(modeGroup);
      cloudBarEl.appendChild(bar);
    }

    async function refreshCloudStatus() {
      if (isDemoMode() || isOfflineStandalone()) {
        cloudStatus = null;
        renderCloudBar();
        return;
      }
      const api = getApi();
      if (!api || typeof api.get !== "function") return;
      try {
        cloudStatus = await api.get("/api/workbench/advisor/cloud/status");
        renderCloudBar();
      } catch (_e) {
        cloudStatus = null;
        renderCloudBar();
      }
    }

    function closeCloudModal() {
      if (cloudModalEl && cloudModalEl.parentNode) {
        cloudModalEl.parentNode.removeChild(cloudModalEl);
      }
      cloudModalEl = null;
    }

    function openCloudModal(initialTab) {
      closeCloudModal();
      const api = getApi();
      const initStatus = cloudStatus || {};
      let activeTab = initialTab === "byok" ? "byok" : "cloud";

      const overlay = el("div", "zk-cmodal-overlay");
      overlay.id = "zk-cloud-modal";
      const box = el("div", "zk-cmodal-box");

      const mHead = el("div", "zk-cmodal-head");
      mHead.appendChild(el("h4", "zk-cmodal-title", "啄客AI 专家智囊团与大模型设置"));
      const mClose = el("button", "zk-head-x", "×");
      mClose.type = "button";
      mClose.addEventListener("click", closeCloudModal);
      mHead.appendChild(mClose);
      box.appendChild(mHead);

      const tabs = el("div", "zk-cmodal-tabs");
      const tabCloud = el("button", "zk-cmodal-tab", initStatus.activated ? "积分充值与授权" : "领码激活（送2000分）");
      tabCloud.type = "button";
      const tabByok = el("button", "zk-cmodal-tab", "接入自有大模型");
      tabByok.type = "button";
      tabs.appendChild(tabCloud);
      tabs.appendChild(tabByok);
      box.appendChild(tabs);

      const bodyHost = el("div", "zk-cmodal-body");
      box.appendChild(bodyHost);
      const feedbackEl = el("div", "zk-cmodal-msg hidden");
      box.appendChild(feedbackEl);

      function showFeedback(msg, isErr) {
        feedbackEl.textContent = msg;
        feedbackEl.classList.remove("hidden", "is-err", "is-ok");
        feedbackEl.classList.add(isErr ? "is-err" : "is-ok");
      }

      function renderBody() {
        const status = cloudStatus || {};
        const promo = status.promo || {};
        const canManage =
          status.can_manage !== undefined
            ? Boolean(status.can_manage)
            : status.eligible_for_cloud === undefined;
        tabCloud.textContent = status.activated ? "积分充值与授权" : "领码激活（送2000分）";
        tabCloud.classList.toggle("is-active", activeTab === "cloud");
        tabByok.classList.toggle("is-active", activeTab === "byok");
        feedbackEl.classList.add("hidden");
        bodyHost.replaceChildren();

        if (activeTab === "cloud") {
          if (!status.activated) {
            if (!canManage) {
              bodyHost.appendChild(
                el("p", "zk-cmodal-p", "云端专家智囊团尚未激活，请联系公司老板或系统管理员在后台激活。"),
              );
              return;
            }
            bodyHost.appendChild(
              el("p", "zk-cmodal-p", promo.promo_subtext || "加新经销官方微信领取专属激活码，即赠 2,000 积分体验新经销行业知识库与专家智囊深度诊断。"),
            );
            if (promo.wechat_qr_data_uri) {
              const qrWrap = el("div", "zk-cmodal-qr");
              const qrImg = document.createElement("img");
              qrImg.src = promo.wechat_qr_data_uri;
              qrImg.alt = "新经销官方微信二维码";
              qrImg.width = 148;
              qrImg.height = 148;
              qrWrap.appendChild(qrImg);
              qrWrap.appendChild(el("div", "zk-cmodal-qr-lbl", `${promo.wechat_display_name || "新经销官方顾问"} · 微信扫码领激活码`));
              bodyHost.appendChild(qrWrap);
            }
            const codeInp = document.createElement("input");
            codeInp.className = "zk-fb-input";
            codeInp.type = "text";
            codeInp.placeholder = "请输入激活码（如 XJX-ZK-XXXX-XXXX-XXXX-XXXX）";
            bodyHost.appendChild(codeInp);

            const urlInp = document.createElement("input");
            urlInp.className = "zk-fb-input";
            urlInp.type = "url";
            urlInp.value = status.cloud_base_url || "";
            urlInp.placeholder = "云端服务地址（安装包已内置时可留空）";
            if (!status.cloud_base_url) {
              bodyHost.appendChild(urlInp);
            }

            const consentLbl = el("label", "zk-cmodal-check");
            const consentCb = document.createElement("input");
            consentCb.type = "checkbox";
            consentLbl.appendChild(consentCb);
            consentLbl.appendChild(
              el("span", "", "我已知晓：仅向云端发送脱敏后的经营趋势比例信号，绝不上传客户真名与原单金额。"),
            );
            bodyHost.appendChild(consentLbl);

            const actBtn = el("button", "zk-cloud-cta-btn is-primary", "立即激活并领取 2,000 积分");
            actBtn.type = "button";
            actBtn.addEventListener("click", async () => {
              if (!api) return;
              actBtn.disabled = true;
              try {
                const res = await api.post("/api/workbench/advisor/cloud/activate", {
                  activation_code: codeInp.value.trim(),
                  cloud_base_url: urlInp.value.trim(),
                  consent_accepted: Boolean(consentCb.checked),
                });
                showFeedback(`激活成功！当前可用积分：${res.balance_credits} 分`, false);
                await refreshCloudStatus();
                setTimeout(closeCloudModal, 900);
              } catch (e) {
                showFeedback(e && e.message ? e.message : "激活失败，请核对激活码", true);
              } finally {
                actBtn.disabled = false;
              }
            });
            bodyHost.appendChild(actBtn);
          } else {
            const bal = status.wallet && typeof status.wallet.balance_credits === "number"
              ? status.wallet.balance_credits
              : "--";
            bodyHost.appendChild(
              el(
                "p",
                "zk-cmodal-p",
                `当前专家智囊团可用额度：${bal} 积分（按问题复杂度自动匹配「专家 / 资深专家 / 专家团」服务）。`,
              ),
            );
            if (!canManage) {
              bodyHost.appendChild(
                el("p", "zk-cmodal-p", "仅老板或系统管理员可兑换充值码或修改云端隐私授权设置。"),
              );
              return;
            }
            const topInp = document.createElement("input");
            topInp.className = "zk-fb-input";
            topInp.type = "text";
            topInp.placeholder = "输入新经销积分充值码（如 XJX-TP-...）";
            bodyHost.appendChild(topInp);

            const redBtn = el("button", "zk-cloud-cta-btn is-primary", "兑换充值码");
            redBtn.type = "button";
            redBtn.addEventListener("click", async () => {
              if (!api) return;
              redBtn.disabled = true;
              try {
                const res = await api.post("/api/workbench/advisor/cloud/redeem", {
                  topup_code: topInp.value.trim(),
                });
                const addedPart = typeof res.credits_added === "number" ? ` +${res.credits_added} 分` : "";
                const balPart = typeof res.balance_credits === "number" ? `当前余额：${res.balance_credits} 分` : "";
                topInp.value = "";
                await refreshCloudStatus();
                renderBody();
                showFeedback([`充值成功${addedPart}！`, balPart].filter(Boolean).join(" "), false);
              } catch (e) {
                showFeedback(e && e.message ? e.message : "充值失败", true);
              } finally {
                redBtn.disabled = false;
              }
            });
            bodyHost.appendChild(redBtn);

            if (canManage) {
              const waivLbl = el("label", "zk-cmodal-check");
              const waivCb = document.createElement("input");
              waivCb.type = "checkbox";
              waivCb.checked = Boolean(status.cloud_sensitive_signal_waiver);
              waivLbl.appendChild(waivCb);
              waivLbl.appendChild(
                el("span", "", "允许毛利/效期/成本类提问也发送脱敏比例信号给云端专家分析（默认仅本机直查）"),
              );
              waivCb.addEventListener("change", async () => {
                if (!api) return;
                const nextChecked = Boolean(waivCb.checked);
                try {
                  await api.post("/api/workbench/advisor/cloud/settings", {
                    cloud_sensitive_signal_waiver: nextChecked,
                  });
                  showFeedback("隐私授权设置已保存", false);
                  await refreshCloudStatus();
                } catch (e) {
                  waivCb.checked = !nextChecked;
                  showFeedback(e && e.message ? e.message : "保存失败", true);
                }
              });
              bodyHost.appendChild(waivLbl);

              const autoExpBox = el("div", "zk-cmodal-subbox");
              const autoExpLbl = el("label", "zk-cmodal-check");
              const autoExpCb = document.createElement("input");
              autoExpCb.type = "checkbox";
              autoExpCb.checked = Boolean(status.admin_auto_expert_enabled);
              autoExpLbl.appendChild(autoExpCb);
              autoExpLbl.appendChild(
                el(
                  "span",
                  "",
                  "老板/管理员「专家团直通」：复杂问题直接启动专家团会诊（默认关闭，设每日上限防误耗）",
                ),
              );
              autoExpBox.appendChild(autoExpLbl);

              const capRow = el("div", "zk-cmodal-cap-row");
              capRow.appendChild(el("span", "zk-cmodal-cap-lbl", "免确认每日积分上限："));
              const capInp = document.createElement("input");
              capInp.type = "number";
              capInp.min = "0";
              capInp.max = "10000";
              capInp.className = "zk-fb-input zk-cmodal-cap-inp";
              capInp.value = String(
                typeof status.admin_auto_expert_daily_cap === "number"
                  ? status.admin_auto_expert_daily_cap
                  : 150,
              );
              const capSaveBtn = el("button", "zk-cloud-cta-btn", "保存免确认设置");
              capSaveBtn.type = "button";
              capSaveBtn.addEventListener("click", async () => {
                if (!api) return;
                capSaveBtn.disabled = true;
                try {
                  await api.post("/api/workbench/advisor/cloud/settings", {
                    admin_auto_expert_enabled: Boolean(autoExpCb.checked),
                    admin_auto_expert_daily_cap: Math.max(0, Math.round(Number(capInp.value) || 0)),
                  });
                  showFeedback("专家免确认设置已保存", false);
                  await refreshCloudStatus();
                } catch (e) {
                  showFeedback(e && e.message ? e.message : "保存失败", true);
                } finally {
                  capSaveBtn.disabled = false;
                }
              });
              capRow.appendChild(capInp);
              capRow.appendChild(capSaveBtn);
              autoExpBox.appendChild(capRow);
              bodyHost.appendChild(autoExpBox);
            }
          }
        } else {
          bodyHost.appendChild(
            el(
              "p",
              "zk-cmodal-p",
              "接入您自己的大模型不消耗专家额度，仅用于分析您自己的账本趋势，不包含新经销行业知识库、专家智囊库与闭源诊断技能。",
            ),
          );
          if (!canManage) {
            bodyHost.appendChild(
              el("p", "zk-cmodal-p", "仅老板或系统管理员可配置或停用租户自有大模型。"),
            );
            return;
          }
          const providers = status.byok_providers || {};
          const provSel = document.createElement("select");
          provSel.className = "zk-fb-input";
          Object.keys(providers).forEach((k) => {
            const opt = document.createElement("option");
            opt.value = k;
            opt.textContent = providers[k].label || k;
            if (k === (status.byok_provider || "deepseek")) opt.selected = true;
            provSel.appendChild(opt);
          });
          bodyHost.appendChild(provSel);

          const bUrl = document.createElement("input");
          bUrl.className = "zk-fb-input";
          bUrl.type = "url";
          bUrl.value = status.byok_base_url || (providers[provSel.value] ? providers[provSel.value].base_url : "");
          bUrl.placeholder = "接口地址（必须 https://，或本机 Ollama http://127.0.0.1:11434）";
          bodyHost.appendChild(bUrl);

          const bModel = document.createElement("input");
          bModel.className = "zk-fb-input";
          bModel.type = "text";
          bModel.value = status.byok_model || (providers[provSel.value] ? providers[provSel.value].default_model : "");
          bModel.placeholder = "模型名称（如 deepseek-chat / qwen-plus）";
          bodyHost.appendChild(bModel);

          const bKey = document.createElement("input");
          bKey.className = "zk-fb-input";
          bKey.type = "password";
          bKey.placeholder = status.byok_has_api_key ? "已保存密钥（留空保持不变）" : "输入您的 API Key（仅加密落盘本机 0600 文件）";
          bodyHost.appendChild(bKey);

          const ollLbl = el("label", "zk-cmodal-check");
          const ollCb = document.createElement("input");
          ollCb.type = "checkbox";
          ollCb.checked = Boolean(status.byok_allow_local_ollama);
          ollLbl.appendChild(ollCb);
          ollLbl.appendChild(el("span", "", "显式授权连接本机 Ollama（127.0.0.1:11434）"));
          bodyHost.appendChild(ollLbl);

          provSel.addEventListener("change", () => {
            const p = providers[provSel.value];
            if (p) {
              bUrl.value = p.base_url || "";
              bModel.value = p.default_model || "";
              ollCb.checked = provSel.value === "ollama_local";
            }
          });

          const btnRow = el("div", "zk-cloud-cta-btns");
          const testBtn = el("button", "zk-cloud-cta-btn", "测试连接");
          testBtn.type = "button";
          testBtn.addEventListener("click", async () => {
            if (!api) return;
            testBtn.disabled = true;
            try {
              const r = await api.post("/api/workbench/advisor/cloud/byok-test", {
                provider: provSel.value,
                base_url: bUrl.value.trim(),
                model: bModel.value.trim(),
                api_key: bKey.value.trim() || null,
                allow_local_ollama: Boolean(ollCb.checked),
              });
              showFeedback(r.message || (r.ok ? "连接正常" : "连接失败"), !r.ok);
            } catch (e) {
              showFeedback(e && e.message ? e.message : "测试失败", true);
            } finally {
              testBtn.disabled = false;
            }
          });
          const saveBtn = el("button", "zk-cloud-cta-btn is-primary", "保存并启用自有模型");
          saveBtn.type = "button";
          let disableBtn = null;
          const setByokBusy = (busy) => {
            testBtn.disabled = busy;
            saveBtn.disabled = busy;
            if (disableBtn) disableBtn.disabled = busy;
          };
          saveBtn.addEventListener("click", async () => {
            if (!api) return;
            setByokBusy(true);
            try {
              await api.post("/api/workbench/advisor/cloud/byok", {
                enabled: true,
                provider: provSel.value,
                base_url: bUrl.value.trim(),
                model: bModel.value.trim(),
                api_key: bKey.value.trim() ? bKey.value.trim() : null,
                allow_local_ollama: Boolean(ollCb.checked),
              });
              selectedChannel = "byok";
              await refreshCloudStatus();
              renderBody();
              showFeedback("自有大模型已保存并启用（不消耗专家额度）", false);
            } catch (e) {
              showFeedback(e && e.message ? e.message : "保存失败", true);
            } finally {
              setByokBusy(false);
            }
          });
          btnRow.appendChild(testBtn);
          btnRow.appendChild(saveBtn);
          if (status.byok_enabled) {
            disableBtn = el("button", "zk-cloud-cta-btn", "停用自有模型");
            disableBtn.type = "button";
            disableBtn.addEventListener("click", async () => {
              if (!api) return;
              setByokBusy(true);
              try {
                await api.post("/api/workbench/advisor/cloud/byok", {
                  enabled: false,
                  provider: status.byok_provider || "deepseek",
                  base_url: status.byok_base_url || "",
                  model: status.byok_model || "",
                  api_key: null,
                  allow_local_ollama: Boolean(status.byok_allow_local_ollama),
                });
                if (selectedChannel === "byok") {
                  selectedChannel = status.cloud_enabled ? "auto" : "local";
                }
                await refreshCloudStatus();
                renderBody();
                showFeedback("已停用自有大模型，已切换本机/默认模式", false);
              } catch (e) {
                showFeedback(e && e.message ? e.message : "停用失败", true);
              } finally {
                setByokBusy(false);
              }
            });
            btnRow.appendChild(disableBtn);
          }
          bodyHost.appendChild(btnRow);
        }
      }

      tabCloud.addEventListener("click", () => {
        activeTab = "cloud";
        renderBody();
      });
      tabByok.addEventListener("click", () => {
        activeTab = "byok";
        renderBody();
      });
      overlay.addEventListener("click", (ev) => {
        if (ev.target === overlay) closeCloudModal();
      });

      renderBody();
      overlay.appendChild(box);
      document.body.appendChild(overlay);
      cloudModalEl = overlay;
    }

    async function pollCloudAdvisorResult(jobToken, pendingRow, initialDelayMs) {
      const mySeq = ++activePollSeq;
      const api = getApi();
      if (!api || typeof api.get !== "function") return;
      const clearPending = () => {
        if (pendingRow && pendingRow.parentNode) {
          pendingRow.parentNode.removeChild(pendingRow);
        }
      };
      let delay = Math.min(10000, Math.max(800, Number(initialDelayMs) || 1500));
      let consecutiveErrors = 0;
      for (let attempt = 0; attempt < 45; attempt++) {
        await new Promise((resolve) => setTimeout(resolve, delay));
        if (mySeq !== activePollSeq) {
          clearPending();
          return;
        }
        try {
          const poll = await api.get(`/api/workbench/advisor/cloud/jobs/${encodeURIComponent(jobToken)}`);
          consecutiveErrors = 0;
          if (mySeq !== activePollSeq) {
            clearPending();
            return;
          }
          if (poll.status === "running") {
            delay = Math.min(10000, Math.max(1000, Number(poll.poll_after_ms) || 1500));
            continue;
          }
          if (poll.status === "ready" && poll.response) {
            clearPending();
            appendBotResponseBubble(poll.response);
            if (cloudStatus && cloudStatus.wallet && typeof poll.balance_credits === "number") {
              cloudStatus.wallet.balance_credits = poll.balance_credits;
              renderCloudBar();
            }
            return;
          }
          if (poll.status === "failed" && poll.response) {
            clearPending();
            const failedResp = Object.assign({}, poll.response);
            if (poll.message) {
              failedResp.disclosure = [failedResp.disclosure, poll.message].filter(Boolean).join(" · ");
            }
            appendBotResponseBubble(failedResp);
            return;
          }
          clearPending();
          appendErrorBubble(poll.message || "云端分析未能完成（费用以账户明细为准），请重试");
          return;
        } catch (_err) {
          consecutiveErrors += 1;
          if (consecutiveErrors >= 3) {
            clearPending();
            appendErrorBubble("云端结果取回中断，已保留您的本机确定性账本结论");
            return;
          }
        }
      }
      clearPending();
      appendErrorBubble("云端深度研判等待超时，请稍后重试或先参考上方本机账本数字");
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

    async function sendConfirmedCloudDiagnosis(cta, chosenTier, statusNoteEl, actionBtns) {
      if (!cta || sending) return;
      const token =
        chosenTier === "expert" ? cta.expert_confirm_token : cta.standard_confirm_token;
      if (!token) {
        if (statusNoteEl) {
          statusNoteEl.textContent = "确认凭证不可用，请重新提问。";
          statusNoteEl.classList.remove("hidden");
        }
        return;
      }
      const myReqSeq = ++activeReqSeq;
      sending = true;
      if (sendBtnEl) sendBtnEl.disabled = true;
      if (statusNoteEl) {
        statusNoteEl.textContent =
          chosenTier === "expert"
            ? "已发起专家团会诊，稍候自动呈现…"
            : "已发起资深专家分析，稍候自动呈现…";
        statusNoteEl.classList.remove("hidden");
      }
      const typingNode = appendTypingBubble();
      try {
        const api = getApi();
        if (!api || typeof api.post !== "function") {
          throw new Error("未初始化 API 客户端");
        }
        const filters =
          cta._orig_filters && typeof cta._orig_filters === "object"
            ? { ...cta._orig_filters }
            : ctx && typeof ctx.getFilters === "function"
              ? { ...(ctx.getFilters() || {}) }
              : {};
        const payload = {
          message: String(cta.original_message || ""),
          allow_llm_polish: true,
          advisor_channel: chosenTier === "expert" ? "cloud_expert" : "cloud_standard",
          trigger_source: "user_confirmed",
          confirm_token: token,
          confirm_message_id: String(cta.confirm_message_id || ""),
          chosen_tier: chosenTier,
          expected_config_version: Number(cta.expected_config_version) || 1,
        };
        if (cta.original_intent) payload.intent = String(cta.original_intent);
        if (cta.original_followup_focus) payload.followup_focus = String(cta.original_followup_focus);
        if (cta._orig_scope) payload.prev_scope = cta._orig_scope;
        if (cta.original_prev_intent) payload.prev_intent = String(cta.original_prev_intent);
        if (typeof cta.original_prev_turn_ts === "number" && cta.original_prev_turn_ts > 0) {
          payload.prev_turn_ts = cta.original_prev_turn_ts;
        }
        if (cta._orig_demo_role_focus) payload.demo_role_focus = cta._orig_demo_role_focus;
        if (cta._orig_role_lens) payload.role_lens = cta._orig_role_lens;
        const qs = buildQueryString(filters);
        const res = await api.post(`/api/workbench/advisor/chat${qs}`, payload);
        if (myReqSeq !== activeReqSeq) {
          if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
          return;
        }
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        if (res && res.intent && res.query_scope) {
          lastTurnIntent = String(res.intent);
          lastTurnScope = res.query_scope || null;
          lastTurnTs = Math.floor(Date.now() / 1000);
        }
        if (res && res.cloud_cta && typeof res.cloud_cta === "object") {
          res.cloud_cta._orig_filters = filters;
          res.cloud_cta._orig_scope = payload.prev_scope;
          if (payload.demo_role_focus) res.cloud_cta._orig_demo_role_focus = payload.demo_role_focus;
          if (payload.role_lens) res.cloud_cta._orig_role_lens = payload.role_lens;
        }
        const addedRow = appendBotResponseBubble(res);
        if (res && res.engine_mode === "cloud_expert_pending" && res.cloud_job_token) {
          pollCloudAdvisorResult(res.cloud_job_token, addedRow, res.cloud_poll_after_ms);
        } else if (res && res.cloud_cta && res.cloud_cta.kind === "tariff_changed") {
          refreshCloudStatus();
        }
      } catch (err) {
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        if (myReqSeq !== activeReqSeq) return;
        if (Array.isArray(actionBtns)) {
          actionBtns.forEach((b) => {
            b.disabled = false;
          });
        }
        appendErrorBubble(err && err.message ? err.message : String(err));
      } finally {
        if (myReqSeq === activeReqSeq) {
          sending = false;
          if (sendBtnEl) sendBtnEl.disabled = false;
          if (inputEl) inputEl.focus();
        }
      }
    }

    async function sendQuestion(rawText, explicitIntent, followupFocus) {
      const text = String(rawText || "").trim();
      if (!text || sending) return;
      if (!isOpen) open();

      const myReqSeq = ++activeReqSeq;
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
        const filters =
          ctx && typeof ctx.getFilters === "function" ? { ...(ctx.getFilters() || {}) } : {};
        const payload = {
          message: text,
          allow_llm_polish: true,
          advisor_channel: selectedChannel || "auto",
        };
        if (explicitIntent) payload.intent = explicitIntent;
        if (followupFocus) payload.followup_focus = String(followupFocus);
        if (lastTurnIntent && lastTurnTs > 0) {
          payload.prev_intent = lastTurnIntent;
          payload.prev_turn_ts = lastTurnTs;
          if (lastTurnScope) payload.prev_scope = lastTurnScope;
        }
        const lensRole = getActiveLensRole();
        if (isDemoMode()) {
          if (
            lensRole === "boss" ||
            lensRole === "ops" ||
            lensRole === "finance" ||
            lensRole === "scm" ||
            lensRole === "sales"
          ) {
            payload.demo_role_focus = lensRole;
            payload.role_lens = lensRole;
          }
        } else if (canSwitchRoleLens() && selectedRoleLens) {
          payload.role_lens = selectedRoleLens;
        }
        const qs = buildQueryString(filters);
        const res = await api.post(`/api/workbench/advisor/chat${qs}`, payload);
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        if (myReqSeq !== activeReqSeq) return;
        if (res && res.intent && res.query_scope) {
          lastTurnIntent = String(res.intent);
          lastTurnScope = res.query_scope || null;
          lastTurnTs = Math.floor(Date.now() / 1000);
        }
        if (res && res.cloud_cta && typeof res.cloud_cta === "object") {
          res.cloud_cta._orig_filters = filters;
          res.cloud_cta._orig_scope = payload.prev_scope;
          if (payload.demo_role_focus) res.cloud_cta._orig_demo_role_focus = payload.demo_role_focus;
          if (payload.role_lens) res.cloud_cta._orig_role_lens = payload.role_lens;
        }
        const addedRow = appendBotResponseBubble(res);
        if (res && res.engine_mode === "cloud_expert_pending" && res.cloud_job_token) {
          pollCloudAdvisorResult(res.cloud_job_token, addedRow, res.cloud_poll_after_ms);
        } else if (res && res.cloud_cta && res.cloud_cta.kind === "tariff_changed") {
          refreshCloudStatus();
        }
      } catch (err) {
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        if (myReqSeq !== activeReqSeq) return;
        appendErrorBubble(err && err.message ? err.message : String(err));
      } finally {
        if (myReqSeq === activeReqSeq) {
          sending = false;
          if (sendBtnEl) sendBtnEl.disabled = false;
          if (inputEl) inputEl.focus();
        }
      }
    }

    function updateHeaderBadges() {
      const role = getActiveLensRole();
      const roleLbl = ROLE_LABELS[role] || role;
      if (rolePillEl) rolePillEl.textContent = roleLbl;
      renderLensBar();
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

      // Role lens switcher bar (shown only for boss/admin/demo)
      lensBarEl = el("div", "zk-lens-bar hidden");
      lensBarEl.id = "zk-advisor-lens-bar";
      panel.appendChild(lensBarEl);

      // Cloud expert advisor / credits / WeChat activation bar
      cloudBarEl = el("div", "zk-cloud-bar hidden");
      cloudBarEl.id = "zk-advisor-cloud-bar";
      panel.appendChild(cloudBarEl);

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
      inputEl.placeholder = "直接问我：卖了多少？哪个大客户停购了？哪批货快过期？";
      inputEl.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) {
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
        el("span", "", "数字直接查本机账本 · 缺数直说“待核”"),
      );
      const mcpShortcut = el(
        "button",
        "zk-foot-link",
        isDemoMode() ? "怎么接公司 ERP" : "连接电脑 AI 助手",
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
        if (ev.key !== "Escape") return;
        if (cloudModalEl && cloudModalEl.isConnected) {
          closeCloudModal();
          return;
        }
        if (isOpen) close();
      });

      updateHeaderBadges();
      renderWelcomeMessage();
      syncThemeBrandAssets();
    }

    function open() {
      ensureMounted();
      isOpen = true;
      updateHeaderBadges();
      refreshCloudStatus();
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
        mcpLink.textContent = hasMcp ? "连接电脑 AI 助手" : "怎么接公司 ERP";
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
      selectedRoleLens = "";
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
