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
    let sessionEpoch = 0;
    let nextCardSeq = 0;
    let latestCardOrigin = null;
    let activePollSeq = 0;
    let activeReqSeq = 0;
    let cloudStatusReqSeq = 0;
    let isLoggingOut = false;
    let channelSwitchedSinceLatestCard = false;
    let walletClock = 0;
    let latestSettledWalletClock = 0;
    let settledWalletBalance = null;
    let nextRecoveryCursor = null;
    const activeJobPolls = new Map();
    const recoveredJobIds = new Set();
    const jobCardsByJobId = new Map();
    const lensTranscripts = new Map();
    let restoringTranscript = false;
    let inputEl = null;
    let sendBtnEl = null;

    function getCurrentLensKey() {
      return `${getEffectiveRole()}::${getActiveLensRole()}`;
    }

    function clearAllLensTranscripts() {
      lensTranscripts.clear();
    }

    function getOrCreateLensBucket(lensKey) {
      const k = lensKey || getCurrentLensKey();
      if (!lensTranscripts.has(k)) {
        lensTranscripts.set(k, {
          entries: [],
          lastTurnIntent: "",
          lastTurnTs: 0,
          lastTurnScope: null,
        });
      }
      return lensTranscripts.get(k);
    }

    function recordTranscriptEntry(entry) {
      if (restoringTranscript || isLoggingOut || !entry) return;
      const bucket = getOrCreateLensBucket(getCurrentLensKey());
      bucket.entries.push(entry);
      if (bucket.entries.length > 24) {
        bucket.entries.splice(0, bucket.entries.length - 24);
      }
      bucket.lastTurnIntent = lastTurnIntent;
      bucket.lastTurnTs = lastTurnTs;
      bucket.lastTurnScope = clonePlainObject(lastTurnScope);
    }

    function updateTranscriptBotEntry(cardId, data, origin) {
      if (restoringTranscript || isLoggingOut || !cardId || !data) return;
      const bucket = lensTranscripts.get(getCurrentLensKey());
      if (!bucket || !Array.isArray(bucket.entries)) return;
      for (let i = bucket.entries.length - 1; i >= 0; i -= 1) {
        const item = bucket.entries[i];
        if (item && item.kind === "bot" && item.cardId === cardId) {
          item.data = clonePlainObject(data);
          item.originMeta = origin
            ? {
                intent: origin.intent || "",
                queryScope: clonePlainObject(origin.queryScope),
                origFilters: clonePlainObject(origin.origFilters),
                turnTs: origin.turnTs || 0,
                channel: origin.channel || "auto",
              }
            : item.originMeta;
          bucket.lastTurnIntent = lastTurnIntent;
          bucket.lastTurnTs = lastTurnTs;
          bucket.lastTurnScope = clonePlainObject(lastTurnScope);
          return;
        }
      }
    }

    function appendNoticeBubble(text) {
      if (!msgListEl || !text) return;
      const note = el("div", "zk-msg-notice", String(text));
      msgListEl.appendChild(note);
    }

    function cancelAllJobPolls() {
      activeJobPolls.forEach((entry) => {
        entry.cancelled = true;
        if (entry.timerId) {
          clearTimeout(entry.timerId);
          entry.timerId = null;
        }
      });
      activeJobPolls.clear();
      recoveredJobIds.clear();
      jobCardsByJobId.clear();
      nextRecoveryCursor = null;
      latestSettledWalletClock = 0;
      settledWalletBalance = null;
    }

    function clonePlainObject(obj) {
      if (!obj || typeof obj !== "object") return null;
      return JSON.parse(JSON.stringify(obj));
    }

    function sanitizeCeilingFilters(rawFilters) {
      const clean = {};
      Object.entries(rawFilters || {}).forEach(([k, v]) => {
        if (k === "category" || k === "sku" || k === "store_key") return;
        if (v !== undefined && v !== null && v !== "") {
          clean[k] = v;
        }
      });
      return clean;
    }

    function buildAttributionScopeFromOrigin(origin) {
      const out = sanitizeCeilingFilters(origin && origin.origFilters);
      const qs = origin && origin.queryScope;
      if (qs && typeof qs === "object") {
        if (qs.period_start) out.period_start = String(qs.period_start);
        if (qs.period_end) out.period_end = String(qs.period_end);
        if (qs.as_of_date) out.as_of_date = String(qs.as_of_date);
        if (qs.category) out.category = String(qs.category);
        if (qs.sku) out.sku = String(qs.sku);
        if (qs.store_key) out.store_key = String(qs.store_key);
      }
      return out;
    }

    function validateCardOrigin(origin, requireFreshTs) {
      if (!origin || typeof origin !== "object") {
        return { ok: false, reason: "missing_origin" };
      }
      if (origin.sessionEpoch !== sessionEpoch) {
        return { ok: false, reason: "session_changed" };
      }
      if (
        origin.effectiveRole !== getEffectiveRole() ||
        origin.roleLens !== getActiveLensRole()
      ) {
        return { ok: false, reason: "role_changed" };
      }
      const qs = origin.queryScope;
      if (
        !qs ||
        typeof qs !== "object" ||
        !qs.period_start ||
        !qs.period_end ||
        !qs.as_of_date
      ) {
        return { ok: false, reason: "missing_scope" };
      }
      if (requireFreshTs) {
        const nowSec = Math.floor(Date.now() / 1000);
        const turnSec = Number(origin.turnTs);
        const ageSec = nowSec - turnSec;
        if (!Number.isFinite(turnSec) || turnSec <= 0 || ageSec < 0 || ageSec > 600) {
          return { ok: false, reason: "expired" };
        }
      }
      return { ok: true, reason: "" };
    }

    function explainInvalidOrigin(reason) {
      if (reason === "expired") {
        return "该历史卡片已超过 10 分钟有效期，为防止串入错误范围，请重新输入要查询的门店、商品或账期。";
      }
      if (reason === "role_changed" || reason === "session_changed") {
        return "当前岗位视角或会话已切换，旧卡片操作已失效，请在新视角下重新提问。";
      }
      return "该卡片缺少可复用的查账范围，请重新输入完整问题确认，不会退回全公司汇总。";
    }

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

    function isRestrictedLensActive() {
      return (
        !isDemoMode() &&
        canSwitchRoleLens() &&
        Boolean(selectedRoleLens) &&
        selectedRoleLens !== getEffectiveRole()
      );
    }

    function withRoleLensQuery(url) {
      if (!isDemoMode() && canSwitchRoleLens() && selectedRoleLens) {
        const sep = url.includes("?") ? "&" : "?";
        return `${url}${sep}role_lens=${encodeURIComponent(selectedRoleLens)}`;
      }
      return url;
    }

    function isExplicitTopicResetUtterance(rawTxt) {
      const s = String(rawTxt || "").trim();
      return /^(?:新问题|换个问题|重新问|另问一个|开启新对话)/.test(s);
    }

    function isExplicitRestrictionUnlockUtterance(rawTxt) {
      const s = String(rawTxt || "").trim();
      if (!s) return false;
      return /(?:允许|可以|恢复|开启|解除)(?:使用)?(?:上云|云端|联网|外传|扣积分|扣费|付费|专家(?:团|分析|诊断)?)|解除(?:本机|离线|禁扣|零外传)(?:限制|锁定)?/.test(
        s,
      );
    }

    function detectTextLocalOrFreeDirective(rawTxt) {
      const s = String(rawTxt || "").trim();
      if (!s || isExplicitRestrictionUnlockUtterance(s)) {
        return { forbidRemote: false, forbidPaid: false };
      }
      if (/并不是(?:不让|不要|禁止|不能)(?:上云|走云端|联网|扣积分|付费)/.test(s)) {
        return { forbidRemote: false, forbidPaid: false };
      }
      const forbidRemote =
        /(?:别|不要|禁止|不准|不得|不能|不让|切勿|请勿|不想|无需|不用)[^，。！？；,!;]{0,12}(?:上云|走云端|发(?:给|送到)?云|联网|外传|传出|离开(?:本机|电脑)|发(?:给|送到)?(?:外部|第三方)|给第三方)|(?:只|仅)(?:走|用|限|在)(?:本机|本地|离线)|零外传/.test(
          s,
        );
      const forbidPaid =
        forbidRemote ||
        /(?:别|不要|禁止|不准|不得|不能|切勿|请勿|不想|无需|不用)[^，。！？；,!;]{0,12}(?:扣积分|扣费|花钱|花一分钱|付费|消费积分|动(?:我的|咱们|账户|账上)?(?:余额|积分)|扣(?:我的|咱们|账户|账上)?(?:余额|积分))|钱我不想花|积分(?:别|不要)扣/.test(
          s,
        );
      return { forbidRemote, forbidPaid };
    }

    function isManualFollowupUtterance(rawTxt) {
      const s = String(rawTxt || "").trim();
      if (!s) return false;
      if (isExplicitTopicResetUtterance(s)) return false;
      if (
        /^(?:那(?!么)|它|另外|还有|再看看|接着|继续|顺着|展开|详细|再说说|多说点|具体呢|然后呢|下一步|沿用|照着|接上文|就着|延续|同一家|还是这家)/.test(
          s,
        )
      ) {
        return true;
      }
      if (
        /(?:展开|详细|具体|深入)(?:说说|讲讲|聊聊|分析|看看)|(?:接着|继续|顺着|基于|按|沿用|照着|就着)(?:刚才|上面|上一轮|前一条|前面|上文)|刚才(?:说的|讲的|那条|那个|的话)|同一家(?:店|门店|客户)?|还是这家(?:店|门店|客户)?/.test(
          s,
        )
      ) {
        return true;
      }
      if (
        /(?:这个|这款|该|此|上面(?:那个|这个)?)(?:商品|单品|品项|SKU|sku|产品|货品|品类|门店|客户|店)|(?:这家|那家)(?:门店|店|客户)|它的/.test(
          s,
        )
      ) {
        return true;
      }
      if (
        s.length <= 14 &&
        (/[呢吗][？?]?$/.test(s) ||
          /(?:上个?月|本月|这个月|今天|(?:往前|朝前).*月|为什么|为啥|怎么回事|怎么破|怎么办)/.test(
            s,
          ))
      ) {
        return true;
      }
      return false;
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
          const baseRole = getEffectiveRole();
          const nextLens =
            item.id === baseRole || (item.id === "boss" && baseRole === "admin")
              ? ""
              : item.id;
          if (selectedRoleLens === nextLens && isCurrent) return;
          const prevLensKey = getCurrentLensKey();
          const prevLensRole = getActiveLensRole();
          const prevBucket = lensTranscripts.get(prevLensKey);
          const prevCount = prevBucket && Array.isArray(prevBucket.entries)
            ? prevBucket.entries.length
            : 0;
          if (prevBucket) {
            prevBucket.lastTurnIntent = lastTurnIntent;
            prevBucket.lastTurnTs = lastTurnTs;
            prevBucket.lastTurnScope = clonePlainObject(lastTurnScope);
          }
          selectedRoleLens = nextLens;
          const nextLensKey = getCurrentLensKey();
          const nextLensRole = getActiveLensRole();
          closeCloudModal();
          cloudStatusReqSeq += 1;
          cloudStatus = null;
          updateHeaderBadges();
          renderWelcomeMessage();
          const savedNext = lensTranscripts.get(nextLensKey);
          if (savedNext && Array.isArray(savedNext.entries) && savedNext.entries.length > 0) {
            restoringTranscript = true;
            try {
              savedNext.entries.forEach((ent) => {
                if (!ent) return;
                if (ent.kind === "user") {
                  appendUserBubble(ent.text || "");
                } else if (ent.kind === "bot" && ent.data) {
                  const restoredOrigin = ent.originMeta
                    ? {
                        cardId: ent.cardId || `zk-card-${++nextCardSeq}`,
                        cloudJobId: "",
                        isRecovered: false,
                        walletSubmitClock: ++walletClock,
                        sessionEpoch,
                        intent: ent.originMeta.intent || "",
                        queryScope: clonePlainObject(ent.originMeta.queryScope),
                        origFilters: clonePlainObject(ent.originMeta.origFilters),
                        turnTs: ent.originMeta.turnTs || 0,
                        effectiveRole: getEffectiveRole(),
                        roleLens: nextLensRole,
                        demoRoleFocus: isDemoMode() ? nextLensRole : "",
                        selectedRoleLens,
                        channel: ent.originMeta.channel || selectedChannel || "auto",
                        forbidRemote: false,
                        forbidPaid: false,
                        forbidPolish: false,
                      }
                    : null;
                  appendBotResponseBubble(ent.data, restoredOrigin);
                }
              });
              lastTurnIntent = savedNext.lastTurnIntent || "";
              lastTurnTs = savedNext.lastTurnTs || 0;
              lastTurnScope = clonePlainObject(savedNext.lastTurnScope);
            } finally {
              restoringTranscript = false;
            }
            appendNoticeBubble(
              `已切回【${ROLE_LABELS[nextLensRole] || nextLensRole}】视角并恢复本视角最近对话（各视角会话严格隔离，点右上角「新对话」可清空）。`,
            );
            scrollToBottom();
          } else if (prevCount > 0) {
            appendNoticeBubble(
              `已切换至【${ROLE_LABELS[nextLensRole] || nextLensRole}】视角；原【${ROLE_LABELS[prevLensRole] || prevLensRole}】对话已暂存，切回即可恢复。`,
            );
          }
          renderCloudBar();
          refreshCloudStatus();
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
      const viewH = Number(msgListEl.clientHeight) || 0;
      const rowH = Number(row.offsetHeight) || 0;
      if (viewH > 0 && rowH > viewH * 0.72) {
        let relTop = 0;
        if (row.offsetParent === msgListEl) {
          relTop = Number(row.offsetTop) || 0;
        } else if (
          typeof row.getBoundingClientRect === "function" &&
          typeof msgListEl.getBoundingClientRect === "function"
        ) {
          const rRect = row.getBoundingClientRect();
          const mRect = msgListEl.getBoundingClientRect();
          relTop = (Number(msgListEl.scrollTop) || 0) + (rRect.top - mRect.top);
        } else {
          relTop = Math.max(0, (Number(row.offsetTop) || 0) - (Number(msgListEl.offsetTop) || 0));
        }
        msgListEl.scrollTop = Math.max(0, Math.round(relTop - 10));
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

    function triggerAction(action, cardOrigin) {
      if (!action) return;
      if (action.kind === "ask") {
        sendQuestion(action.target, "", "", cardOrigin);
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
        if (cardOrigin !== undefined && cardOrigin !== null) {
          const chk = validateCardOrigin(cardOrigin, true);
          if (!chk.ok) {
            appendErrorBubble(explainInvalidOrigin(chk.reason));
            return;
          }
          if (ctx && typeof ctx.openAttribution === "function") {
            const attrScope = buildAttributionScopeFromOrigin(cardOrigin);
            const skuArg =
              cardOrigin.queryScope && cardOrigin.queryScope.sku
                ? String(cardOrigin.queryScope.sku)
                : "";
            ctx.openAttribution(skuArg, attrScope);
          }
          return;
        }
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
          return;
        }
        if (ctx && typeof ctx.openMcpGuide === "function") {
          close();
          ctx.openMcpGuide();
          return;
        }
        if (ctx && typeof ctx.openErpGuide === "function") {
          close();
          ctx.openErpGuide();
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
      sessionEpoch += 1;
      latestCardOrigin = null;
      lastTurnIntent = "";
      lastTurnTs = 0;
      lastTurnScope = null;
      activeReqSeq += 1;
      activePollSeq += 1;
      cancelAllJobPolls();
      sending = false;
      if (sendBtnEl) sendBtnEl.disabled = false;
      if (!msgListEl) return;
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
        btn.addEventListener("click", () => sendQuestion(c.prompt, c.intent, "", { isStarter: true }));
        grid.appendChild(btn);
      });
      bubble.appendChild(grid);

      const chipRow = el("div", "zk-chip-row");
      chips.forEach((ch) => {
        const b = el("button", "zk-chip", ch.label);
        b.type = "button";
        b.addEventListener("click", () => sendQuestion(ch.prompt, ch.intent, "", { isStarter: true }));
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
      recordTranscriptEntry({ kind: "user", text: String(text || "") });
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

    function renderBotBubbleContents(bubble, data, cardOrigin, row) {
      bubble.replaceChildren();
      const localHost = el("div", "zk-card-local");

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
      const engBadgeNode = el("span", `zk-b-eng ${engInfo.cls}`, engText);
      meta.appendChild(engBadgeNode);
      const ts = nowTimeLabel();
      if (ts) meta.appendChild(el("span", "zk-b-time", ts));
      localHost.appendChild(meta);

      // Reply paragraph (P2-5 修复：多行云端结论拆为加粗首行结论 + 分条判断，告别流水账)
      const replyLines = String(data.reply || "已完成数据核对。")
        .split(/\r?\n+/)
        .map((ln) => cleanPlainLine(ln))
        .filter(Boolean);
      if (replyLines.length <= 1) {
        localHost.appendChild(
          el("p", "zk-b-text", keepNegTogether(replyLines[0] || "已完成数据核对。")),
        );
      } else {
        const leadP = el("p", "zk-b-text zk-b-lead");
        leadP.appendChild(el("strong", "", keepNegTogether(replyLines[0])));
        localHost.appendChild(leadP);
        const claimUl = el("ul", "zk-b-list zk-b-claims");
        replyLines.slice(1).forEach((ln) => {
          claimUl.appendChild(el("li", "", keepNegTogether(ln)));
        });
        localHost.appendChild(claimUl);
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
        localHost.appendChild(mGrid);
      }

      // Bullet takeaways
      const bullets = Array.isArray(data.bullets) ? data.bullets : [];
      if (bullets.length) {
        const ul = el("ul", "zk-b-list");
        bullets.forEach((bTxt) => {
          ul.appendChild(el("li", "", keepNegTogether(cleanPlainLine(bTxt))));
        });
        localHost.appendChild(ul);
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
            if (cardOrigin !== undefined && cardOrigin !== null) {
              const chk = validateCardOrigin(cardOrigin, true);
              if (!chk.ok) {
                appendErrorBubble(explainInvalidOrigin(chk.reason));
                return;
              }
            }
            if (ctx && typeof ctx.openReceipt === "function") {
              ctx.openReceipt(dr.doc_ref);
            }
          });
          docBox.appendChild(btn);
        });
        localHost.appendChild(docBox);
      }

      // Action buttons
      const actions = Array.isArray(data.actions) ? data.actions : [];
      if (actions.length) {
        const actRow = el("div", "zk-act-row");
        actions.forEach((act) => {
          const btn = el("button", "zk-act-btn", act.label || "查看");
          btn.type = "button";
          btn.addEventListener("click", () => triggerAction(act, cardOrigin));
          actRow.appendChild(btn);
        });
        localHost.appendChild(actRow);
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
            sendQuestion(sg.prompt || sg.label, sg.intent || "", sg.followup_focus || "", cardOrigin),
          );
          chipRow.appendChild(b);
        });
        sugBox.appendChild(chipRow);
        localHost.appendChild(sugBox);
      }

      // 3-state feedback bar for growth_meta_diagnosis (100% pure DOM API, zero innerHTML)
      if (data.intent === "growth_meta_diagnosis") {
        localHost.appendChild(buildDiagnosisFeedbackBar(data));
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
        localHost.appendChild(kbBox);
      }

      // Disclosure footer
      if (data.disclosure) {
        localHost.appendChild(el("div", "zk-b-disc", data.disclosure));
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
              sendConfirmedCloudDiagnosis(cta, "expert", statusNote, actionBtns, cardOrigin, row);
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
              sendConfirmedCloudDiagnosis(cta, "standard", statusNote, actionBtns, cardOrigin, row);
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
        localHost.appendChild(ctaBox);
      }

      // 独立云端异步任务状态区（与本机正文物理分离，轮询更新/异常/超时绝不抹除 localHost）
      const cloudSlot = el("div", "zk-card-cloud-slot hidden");
      if (data.engine_mode === "cloud_expert_pending") {
        cloudSlot.classList.remove("hidden");
        cloudSlot.appendChild(
          el(
            "div",
            "zk-cloud-cta-msg",
            "已受理云端专家分析，正在取回结果（上方本机确定性数字可直接使用）…",
          ),
        );
      }

      bubble.appendChild(localHost);
      bubble.appendChild(cloudSlot);
      if (row) {
        const initReply = data && data.reply ? String(data.reply).trim() : "";
        if (
          !row._zkInitialLocalReply &&
          initReply &&
          initReply !== "已恢复刷新前已受理的云端专家任务，正在取回结果…"
        ) {
          row._zkInitialLocalReply = initReply;
        }
        row._zkBubble = bubble;
        row._zkLocalHost = localHost;
        row._zkCloudSlot = cloudSlot;
        row._zkEngBadge = engBadgeNode;
        row._zkCardOrigin = cardOrigin || null;
      }
    }

    function appendBotResponseBubble(data, cardOrigin) {
      if (!msgListEl) return null;
      const row = el("div", "zk-msg zk-msg-bot");
      const cid = (cardOrigin && cardOrigin.cardId) || `zk-card-${++nextCardSeq}`;
      row.setAttribute("data-card-id", cid);
      const avWrap = el("div", "zk-msg-av");
      avWrap.appendChild(makeAvatarImg("zk-av-img", 30));
      row.appendChild(avWrap);

      const bubble = el("div", "zk-bubble zk-bubble-bot");
      renderBotBubbleContents(bubble, data, cardOrigin, row);

      row.appendChild(bubble);
      msgListEl.appendChild(row);
      recordTranscriptEntry({
        kind: "bot",
        cardId: cid,
        data: clonePlainObject(data),
        originMeta: cardOrigin
          ? {
              intent: cardOrigin.intent || "",
              queryScope: clonePlainObject(cardOrigin.queryScope),
              origFilters: clonePlainObject(cardOrigin.origFilters),
              turnTs: cardOrigin.turnTs || 0,
              channel: cardOrigin.channel || "auto",
            }
          : null,
      });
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
      if (
        isLoggingOut ||
        isDemoMode() ||
        isOfflineStandalone() ||
        isRestrictedLensActive() ||
        getActiveLensRole() === "sales" ||
        !cloudStatus
      ) {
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
              if (selectedChannel !== m.id) {
                selectedChannel = m.id;
                channelSwitchedSinceLatestCard = true;
              }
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
          if (selectedChannel !== m.id) {
            selectedChannel = m.id;
            channelSwitchedSinceLatestCard = true;
          }
          renderCloudBar();
        });
        modeGroup.appendChild(b);
      });
      bar.appendChild(modeGroup);
      cloudBarEl.appendChild(bar);
    }

    async function refreshCloudStatus() {
      const mySeq = ++cloudStatusReqSeq;
      if (
        isLoggingOut ||
        isDemoMode() ||
        isOfflineStandalone() ||
        isRestrictedLensActive() ||
        getActiveLensRole() === "sales"
      ) {
        cloudStatus = null;
        renderCloudBar();
        return false;
      }
      const api = getApi();
      if (!api || typeof api.get !== "function") return false;
      const myEpoch = sessionEpoch;
      const myRole = getEffectiveRole();
      const myLens = getActiveLensRole();
      const reqStartClock = ++walletClock;
      const isStaleStatusCall = () =>
        isLoggingOut ||
        mySeq !== cloudStatusReqSeq ||
        myEpoch !== sessionEpoch ||
        myRole !== getEffectiveRole() ||
        myLens !== getActiveLensRole() ||
        isRestrictedLensActive() ||
        getActiveLensRole() === "sales";
      try {
        const nextStatus = await api.get(withRoleLensQuery("/api/workbench/advisor/cloud/status"));
        if (isStaleStatusCall()) {
          return false;
        }
        if (
          nextStatus &&
          nextStatus.wallet &&
          typeof nextStatus.wallet.balance_credits === "number"
        ) {
          if (reqStartClock > latestSettledWalletClock) {
            settledWalletBalance = nextStatus.wallet.balance_credits;
            latestSettledWalletClock = ++walletClock;
          } else if (settledWalletBalance !== null) {
            nextStatus.wallet.balance_credits = settledWalletBalance;
          }
        }
        cloudStatus = nextStatus;
        renderCloudBar();
        return true;
      } catch (_e) {
        if (isStaleStatusCall()) {
          return false;
        }
        cloudStatus = null;
        renderCloudBar();
        return false;
      }
    }

    function closeCloudModal() {
      if (
        cloudModalEl &&
        cloudModalEl.parentNode &&
        typeof cloudModalEl.parentNode.removeChild === "function"
      ) {
        cloudModalEl.parentNode.removeChild(cloudModalEl);
      } else if (cloudModalEl && typeof cloudModalEl.remove === "function") {
        cloudModalEl.remove();
      }
      cloudModalEl = null;
    }

    function openCloudModal(initialTab) {
      closeCloudModal();
      if (
        isLoggingOut ||
        isDemoMode() ||
        isOfflineStandalone() ||
        isRestrictedLensActive() ||
        getActiveLensRole() === "sales"
      ) {
        return;
      }
      const api = getApi();
      const modalEpoch = sessionEpoch;
      const modalRole = getEffectiveRole();
      const modalLens = getActiveLensRole();
      function isModalIdentityValid() {
        return (
          !isLoggingOut &&
          modalEpoch === sessionEpoch &&
          modalRole === getEffectiveRole() &&
          modalLens === getActiveLensRole() &&
          !isRestrictedLensActive() &&
          getActiveLensRole() !== "sales"
        );
      }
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
            urlInp.placeholder = "云端服务地址（https://...，安装包已内置时可留空）";
            if (!status.cloud_base_url) {
              const urlHint = status.cloud_url_hint || promo.manifest_hint || "";
              if (urlHint) {
                bodyHost.appendChild(el("p", "zk-cmodal-p zk-cmodal-hint", urlHint));
              }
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
              if (!api || !isModalIdentityValid()) {
                closeCloudModal();
                return;
              }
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
              if (!api || !isModalIdentityValid()) {
                closeCloudModal();
                return;
              }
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
                if (!api || !isModalIdentityValid()) {
                  waivCb.checked = !waivCb.checked;
                  closeCloudModal();
                  return;
                }
                const nextChecked = Boolean(waivCb.checked);
                const settingsBody = {
                  cloud_sensitive_signal_waiver: nextChecked,
                };
                if (selectedRoleLens) settingsBody.role_lens = selectedRoleLens;
                try {
                  await api.post("/api/workbench/advisor/cloud/settings", settingsBody);
                  if (!isModalIdentityValid()) return;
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
                if (!api || !isModalIdentityValid()) {
                  closeCloudModal();
                  return;
                }
                capSaveBtn.disabled = true;
                const capBody = {
                  admin_auto_expert_enabled: Boolean(autoExpCb.checked),
                  admin_auto_expert_daily_cap: Math.max(0, Math.round(Number(capInp.value) || 0)),
                };
                if (selectedRoleLens) capBody.role_lens = selectedRoleLens;
                try {
                  await api.post("/api/workbench/advisor/cloud/settings", capBody);
                  if (!isModalIdentityValid()) return;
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
            if (!api || !isModalIdentityValid()) {
              closeCloudModal();
              return;
            }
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
            if (!api || !isModalIdentityValid()) {
              closeCloudModal();
              return;
            }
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
              if (!api || !isModalIdentityValid()) {
                closeCloudModal();
                return;
              }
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

    function setCardCloudSlotStatus(targetRow, badgeLabel, statusMsg, refetchFn) {
      if (!targetRow) return;
      if (targetRow._zkEngBadge && badgeLabel) {
        targetRow._zkEngBadge.className = "zk-b-eng zk-eng-sql";
        targetRow._zkEngBadge.textContent = badgeLabel;
      }
      const slot = targetRow._zkCloudSlot;
      if (!slot) return;
      slot.replaceChildren();
      slot.classList.remove("hidden");
      slot.appendChild(el("div", "zk-cloud-cta-msg", statusMsg));
      if (typeof refetchFn === "function") {
        const btnWrap = el("div", "zk-cloud-cta-btns");
        const refetchBtn = el("button", "zk-cloud-cta-btn zk-job-refetch-btn", "重新取回");
        refetchBtn.type = "button";
        refetchBtn.addEventListener("click", () => {
          refetchBtn.disabled = true;
          refetchFn(refetchBtn);
        });
        btnWrap.appendChild(refetchBtn);
        slot.appendChild(btnWrap);
      }
    }

    function overlayScopeDatesOnFilters(baseFilters, scopeObj) {
      const clean = sanitizeCeilingFilters(baseFilters);
      if (scopeObj && typeof scopeObj === "object") {
        if (scopeObj.period_start) clean.period_start = String(scopeObj.period_start);
        if (scopeObj.period_end) clean.period_end = String(scopeObj.period_end);
        if (scopeObj.as_of_date) clean.as_of_date = String(scopeObj.as_of_date);
      }
      return clean;
    }

    function applyCompletedJobPayloadToCard(targetRow, poll, cardOrigin) {
      if (isLoggingOut || !targetRow || !targetRow._zkBubble || !poll || !poll.response) return;
      const effOrigin = (targetRow && targetRow._zkCardOrigin) || cardOrigin;
      if (
        poll.response.role &&
        String(poll.response.role) !== getActiveLensRole() &&
        isRestrictedLensActive()
      ) {
        return;
      }
      if (effOrigin && poll.response.query_scope && typeof poll.response.query_scope === "object") {
        effOrigin.queryScope = clonePlainObject(poll.response.query_scope);
        if (effOrigin.isRecovered) {
          effOrigin.origFilters = overlayScopeDatesOnFilters(
            effOrigin.origFilters,
            poll.response.query_scope,
          );
        }
      }
      if (effOrigin && effOrigin.cloudJobId && jobCardsByJobId.has(effOrigin.cloudJobId)) {
        const reg = jobCardsByJobId.get(effOrigin.cloudJobId);
        reg.settled = true;
        reg.polling = false;
      }
      let respToRender = poll.response;
      const origLocal = targetRow._zkInitialLocalReply || "";
      if (origLocal) {
        const nextReply = String(poll.response.reply || "");
        const nextBullets = Array.isArray(poll.response.bullets) ? poll.response.bullets : [];
        const combinedBullets = nextBullets.join("\n");
        if (!nextReply.includes(origLocal) && !combinedBullets.includes(origLocal)) {
          respToRender = Object.assign({}, poll.response, {
            bullets: [`【本机核验】${origLocal}`].concat(nextBullets),
          });
        }
      }
      renderBotBubbleContents(targetRow._zkBubble, respToRender, effOrigin, targetRow);
      updateTranscriptBotEntry(
        targetRow.getAttribute("data-card-id") || (effOrigin && effOrigin.cardId) || "",
        respToRender,
        effOrigin,
      );
      scrollRowIntoView(targetRow);
      if (typeof poll.balance_credits === "number") {
        const submitClk = Number((effOrigin && effOrigin.walletSubmitClock) || 0);
        if (settledWalletBalance === null || submitClk > latestSettledWalletClock) {
          settledWalletBalance = poll.balance_credits;
          latestSettledWalletClock = ++walletClock;
        } else {
          settledWalletBalance = Math.min(settledWalletBalance, poll.balance_credits);
        }
        if (cloudStatus && cloudStatus.wallet) {
          cloudStatus.wallet.balance_credits = settledWalletBalance;
          renderCloudBar();
        }
      }
    }

    async function fetchSingleCloudJobResult(jobToken, targetRow, cardOrigin, myEpoch) {
      const api = getApi();
      if (
        isLoggingOut ||
        !api ||
        typeof api.get !== "function" ||
        myEpoch !== sessionEpoch
      ) {
        return null;
      }
      const expectedLens = (cardOrigin && cardOrigin.roleLens) || getActiveLensRole();
      if (
        isRestrictedLensActive() ||
        getActiveLensRole() === "sales" ||
        getActiveLensRole() !== expectedLens
      ) {
        return { terminal: true };
      }
      if (isOfflineStandalone()) {
        setCardCloudSlotStatus(
          targetRow,
          "本机账本直查",
          "当前处于离线/零出网锁定环境，暂停远程取回，已保留上方本机账本结论。",
          null,
        );
        return { terminal: true };
      }
      const poll = await api.get(
        withRoleLensQuery(`/api/workbench/advisor/cloud/jobs/${encodeURIComponent(jobToken)}`),
      );
      if (
        isLoggingOut ||
        myEpoch !== sessionEpoch ||
        isRestrictedLensActive() ||
        getActiveLensRole() === "sales" ||
        getActiveLensRole() !== expectedLens
      ) {
        return { terminal: true };
      }
      if (!poll || poll.status === "running") {
        return {
          terminal: false,
          pollAfterMs: Math.min(10000, Math.max(1000, Number(poll && poll.poll_after_ms) || 1500)),
        };
      }
      if (poll.status === "ready" && poll.response) {
        applyCompletedJobPayloadToCard(targetRow, poll, cardOrigin);
        return { terminal: true };
      }
      const effOrigin = (targetRow && targetRow._zkCardOrigin) || cardOrigin;
      if (effOrigin && effOrigin.cloudJobId && jobCardsByJobId.has(effOrigin.cloudJobId)) {
        const reg = jobCardsByJobId.get(effOrigin.cloudJobId);
        reg.settled = true;
        reg.polling = false;
      }
      if (poll.status === "failed") {
        if (poll.response && targetRow && targetRow._zkBubble) {
          const failedResp = Object.assign({}, poll.response);
          if (poll.message) {
            failedResp.disclosure = [failedResp.disclosure, poll.message].filter(Boolean).join(" · ");
          }
          renderBotBubbleContents(targetRow._zkBubble, failedResp, effOrigin, targetRow);
        }
        setCardCloudSlotStatus(
          targetRow,
          "本机账本直查",
          poll.message || "云端专家分析未能完成，已保留本机确定性结论（费用以账户明细为准）",
          null,
        );
        return { terminal: true };
      }
      setCardCloudSlotStatus(
        targetRow,
        "本机账本直查",
        poll.message || "云端任务已过交付期或不可恢复，已保留上方本机结论（未自动重购，费用以账户明细为准）",
        null,
      );
      return { terminal: true };
    }

    async function pollCloudAdvisorResult(jobToken, pendingRow, initialDelayMs, cardOrigin) {
      const api = getApi();
      if (!api || typeof api.get !== "function" || !jobToken || !pendingRow) return;
      if (isOfflineStandalone()) {
        setCardCloudSlotStatus(
          pendingRow,
          "本机账本直查",
          "当前处于离线/零出网锁定环境，未发起远程轮询，已保留本机账本结论。",
          null,
        );
        return;
      }
      const myEpoch = sessionEpoch;
      const pollKey = `${(cardOrigin && cardOrigin.cardId) || "card"}:${jobToken}`;
      if (activeJobPolls.has(pollKey)) {
        const prev = activeJobPolls.get(pollKey);
        prev.cancelled = true;
        if (prev.timerId) clearTimeout(prev.timerId);
      }
      const entry = { cancelled: false, timerId: null };
      activeJobPolls.set(pollKey, entry);

      const makeManualRefetch = () => async (btnEl) => {
        if (myEpoch !== sessionEpoch) return;
        setCardCloudSlotStatus(
          pendingRow,
          "云端结果取回中…",
          "正在取回原已受理任务结果（不重复扣费）…",
          null,
        );
        try {
          const res = await fetchSingleCloudJobResult(jobToken, pendingRow, cardOrigin, myEpoch);
          if (myEpoch !== sessionEpoch) return;
          if (res && !res.terminal) {
            setCardCloudSlotStatus(
              pendingRow,
              "本机账本直查",
              "云端专家仍在研判中，已保留本机确定性结论，您可稍后再次点重新取回（不重购）。",
              makeManualRefetch(),
            );
          }
        } catch (err) {
          if (myEpoch !== sessionEpoch) return;
          if (btnEl) btnEl.disabled = false;
          const errMsg = err && err.message ? String(err.message) : "";
          setCardCloudSlotStatus(
            pendingRow,
            "本机账本直查",
            errMsg
              ? `取回暂未成功（${errMsg}），已保留本机结论，未重复扣费。`
              : "云端结果暂未取回，已保留本机确定性结论（未重复扣费）。",
            makeManualRefetch(),
          );
        }
      };

      let delay = Math.min(10000, Math.max(800, Number(initialDelayMs) || 1500));
      let consecutiveErrors = 0;
      try {
        for (let attempt = 0; attempt < 45; attempt++) {
          await new Promise((resolve) => {
            entry.timerId = setTimeout(() => {
              entry.timerId = null;
              resolve();
            }, delay);
          });
          if (entry.cancelled || myEpoch !== sessionEpoch) {
            return;
          }
          try {
            const step = await fetchSingleCloudJobResult(jobToken, pendingRow, cardOrigin, myEpoch);
            if (entry.cancelled || myEpoch !== sessionEpoch) return;
            consecutiveErrors = 0;
            if (!step || step.terminal) {
              return;
            }
            delay = step.pollAfterMs;
          } catch (err) {
            if (entry.cancelled || myEpoch !== sessionEpoch) return;
            const errTxt = err && err.message ? String(err.message) : "";
            if (
              errTxt.includes("零外传") ||
              errTxt.includes("zero_egress") ||
              errTxt.includes("无权取回") ||
              errTxt.includes("岗位已变更") ||
              errTxt.includes("可见范围已变更")
            ) {
              setCardCloudSlotStatus(
                pendingRow,
                "本机账本直查",
                `${errTxt}（已停止远程轮询并保留本机确定性结论）`,
                null,
              );
              return;
            }
            consecutiveErrors += 1;
            if (consecutiveErrors >= 3) {
              setCardCloudSlotStatus(
                pendingRow,
                "本机账本直查",
                "云端结果取回暂遇网络中断，已完整保留上方本机确定性结论（可点重新取回，不重购）。",
                makeManualRefetch(),
              );
              return;
            }
          }
        }
        if (!entry.cancelled && myEpoch === sessionEpoch) {
          setCardCloudSlotStatus(
            pendingRow,
            "本机账本直查",
            "云端深度研判等待超时，已保留上方本机账本结论（可稍后点击重新取回，绝不重复购买）。",
            makeManualRefetch(),
          );
        }
      } finally {
        if (activeJobPolls.get(pollKey) === entry) {
          activeJobPolls.delete(pollKey);
        }
      }
    }

    function renderRecoverMoreButton() {
      if (!msgListEl) return;
      Array.from(msgListEl.children || []).forEach((ch) => {
        if (ch && String(ch.className || "").includes("zk-recover-more-row")) {
          msgListEl.removeChild(ch);
        }
      });
      if (!nextRecoveryCursor || isLoggingOut) return;
      const curToLoad = nextRecoveryCursor;
      const moreRow = el("div", "zk-msg zk-msg-bot zk-recover-more-row");
      const moreBtn = el("button", "zk-cloud-cta-btn zk-recover-more-btn", "加载更多历史分析");
      moreBtn.type = "button";
      moreBtn.addEventListener("click", () => {
        moreBtn.disabled = true;
        recoverRecentCloudJobs(curToLoad);
      });
      moreRow.appendChild(moreBtn);
      msgListEl.appendChild(moreRow);
    }

    async function recoverRecentCloudJobs(cursorOpt) {
      if (
        isLoggingOut ||
        isDemoMode() ||
        isOfflineStandalone() ||
        isRestrictedLensActive() ||
        getActiveLensRole() === "sales"
      ) {
        return;
      }
      const api = getApi();
      if (!api || typeof api.get !== "function") return;
      const myEpoch = sessionEpoch;
      const expectedRole = getEffectiveRole();
      const expectedLens = getActiveLensRole();
      const cursorParam =
        typeof cursorOpt === "string" && cursorOpt.trim()
          ? `?cursor=${encodeURIComponent(cursorOpt.trim())}`
          : "";
      try {
        const res = await api.get(
          withRoleLensQuery(`/api/workbench/advisor/cloud/jobs-recent${cursorParam}`),
        );
        if (
          isLoggingOut ||
          myEpoch !== sessionEpoch ||
          getEffectiveRole() !== expectedRole ||
          isRestrictedLensActive() ||
          getActiveLensRole() !== expectedLens ||
          !res ||
          !Array.isArray(res.items)
        ) {
          return;
        }
        res.items.forEach((item) => {
          if (!item || !item.cloud_job_id) return;
          const jid = String(item.cloud_job_id);
          if (recoveredJobIds.has(jid) || jobCardsByJobId.has(jid)) {
            recoveredJobIds.add(jid);
            return;
          }
          const itemRole =
            (item.response && item.response.role) ||
            (item.local_draft && item.local_draft.role) ||
            "";
          if (itemRole && String(itemRole) !== expectedLens) {
            return;
          }
          recoveredJobIds.add(jid);
          const curFilters =
            ctx && typeof ctx.getFilters === "function" ? { ...(ctx.getFilters() || {}) } : {};
          const recOpts = {
            updateLatestManual: false,
            isRecovered: true,
            cloudJobId: jid,
            turnTsOverride:
              typeof item.created_at_ts === "number" && item.created_at_ts > 0
                ? item.created_at_ts
                : null,
          };
          if (item.context_missing) {
            const infoData = {
              intent: "overview",
              intent_label: "历史任务状态",
              engine_mode: "deterministic",
              reply:
                item.message ||
                "检测到近期已受理任务，本机临时密钥已失效，未自动重购，费用状态请以账户明细为准。",
              metrics: [],
              bullets: [],
              doc_refs: [],
              actions: [],
              suggestions: [],
              disclosure: "刷新恢复核查 · 零自动重购",
            };
            const row = appendBotResponseBubble(infoData, null);
            jobCardsByJobId.set(jid, { row, origin: null, polling: false, settled: true });
            return;
          }
          if (item.status === "running" && item.recovery_token) {
            const draftData =
              item.local_draft && typeof item.local_draft === "object"
                ? Object.assign({}, item.local_draft, { engine_mode: "cloud_expert_pending" })
                : {
                    intent: "overview",
                    intent_label: "恢复云端任务",
                    engine_mode: "cloud_expert_pending",
                    cloud_actual_tier: item.mode || "standard",
                    reply: "已恢复刷新前已受理的云端专家任务，正在取回结果…",
                    metrics: [],
                    bullets: [],
                    doc_refs: [],
                    actions: [],
                    suggestions: [],
                    disclosure: "刷新恢复 · 未重复扣费",
                  };
            const recFilters = overlayScopeDatesOnFilters(curFilters, draftData.query_scope);
            const recOrigin = makeCardOriginFromResponse(
              draftData,
              recFilters,
              null,
              selectedChannel,
              expectedLens,
              recOpts,
            );
            const row = appendBotResponseBubble(draftData, recOrigin);
            jobCardsByJobId.set(jid, { row, origin: recOrigin, polling: true, settled: false });
            pollCloudAdvisorResult(item.recovery_token, row, 800, recOrigin);
            return;
          }
          if ((item.status === "ready" || item.status === "failed") && item.response) {
            const recFilters = overlayScopeDatesOnFilters(
              curFilters,
              (item.response && item.response.query_scope) ||
                (item.local_draft && item.local_draft.query_scope),
            );
            const recOrigin = makeCardOriginFromResponse(
              item.response,
              recFilters,
              null,
              selectedChannel,
              expectedLens,
              recOpts,
            );
            const row = appendBotResponseBubble(item.response, recOrigin);
            jobCardsByJobId.set(jid, { row, origin: recOrigin, polling: false, settled: true });
          }
        });
        nextRecoveryCursor =
          res.has_more && typeof res.next_cursor === "string" && res.next_cursor
            ? res.next_cursor
            : null;
        renderRecoverMoreButton();
      } catch (_e) {
        /* 恢复探测失败不阻断本机正常查账 */
      }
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

    function makeCardOriginFromResponse(res, ceilingFilters, payload, effChannel, lensRole, opts) {
      const qsObj =
        res && res.query_scope && typeof res.query_scope === "object"
          ? clonePlainObject(res.query_scope)
          : null;
      const turnTs =
        opts && typeof opts.turnTsOverride === "number" && opts.turnTsOverride > 0
          ? opts.turnTsOverride
          : Math.floor(Date.now() / 1000);
      const textDir = detectTextLocalOrFreeDirective(payload && payload.message);
      const forbidRemote = Boolean(
        (qsObj && qsObj.forbid_remote) ||
          (res && (res.forbid_remote || res.forbid_cloud)) ||
          (payload && payload.forbid_remote) ||
          textDir.forbidRemote,
      );
      const forbidPaid = Boolean(
        forbidRemote ||
          (qsObj && qsObj.forbid_paid) ||
          (res && res.forbid_paid) ||
          (payload && payload.forbid_paid) ||
          textDir.forbidPaid,
      );
      const forbidPolish = Boolean(
        forbidPaid ||
          (qsObj && qsObj.forbid_polish) ||
          (res && res.forbid_polish) ||
          (payload && payload.forbid_polish),
      );
      if (qsObj) {
        if (forbidRemote) qsObj.forbid_remote = true;
        if (forbidPaid) qsObj.forbid_paid = true;
        if (forbidPolish) qsObj.forbid_polish = true;
      }
      const cloudJobId =
        (opts && opts.cloudJobId && String(opts.cloudJobId)) ||
        (res && res.cloud_job_id && String(res.cloud_job_id)) ||
        "";
      const isRecovered = Boolean(opts && opts.isRecovered);
      const cleanOrigFilters = isRecovered
        ? overlayScopeDatesOnFilters(ceilingFilters, qsObj)
        : sanitizeCeilingFilters(ceilingFilters);
      const origin = {
        cardId: `zk-card-${++nextCardSeq}`,
        cloudJobId,
        isRecovered,
        walletSubmitClock: ++walletClock,
        sessionEpoch,
        intent: res && res.intent ? String(res.intent) : "",
        queryScope: qsObj,
        origFilters: cleanOrigFilters,
        turnTs,
        effectiveRole: getEffectiveRole(),
        roleLens: lensRole || getActiveLensRole(),
        demoRoleFocus: (payload && payload.demo_role_focus) || "",
        selectedRoleLens: (payload && payload.role_lens) || "",
        channel: effChannel || selectedChannel || "auto",
        forbidRemote,
        forbidPaid,
        forbidPolish,
      };
      const updateManual = !opts || opts.updateLatestManual !== false;
      if (updateManual && origin.intent && origin.queryScope) {
        latestCardOrigin = origin;
        lastTurnIntent = origin.intent;
        lastTurnScope = origin.queryScope;
        lastTurnTs = origin.turnTs;
        channelSwitchedSinceLatestCard = false;
      }
      return origin;
    }

    function bindOrAppendChatResultCard(res, newOrigin, targetRow) {
      const jid = res && res.cloud_job_id ? String(res.cloud_job_id) : "";
      const isPendingJob = Boolean(
        res && res.engine_mode === "cloud_expert_pending" && res.cloud_job_token,
      );
      if (jid && jobCardsByJobId.has(jid)) {
        const existing = jobCardsByJobId.get(jid);
        recoveredJobIds.add(jid);
        existing.origin = newOrigin;
        if (existing.row && existing.row.parentNode === msgListEl) {
          existing.row._zkCardOrigin = newOrigin;
          if (!existing.settled && existing.row._zkBubble) {
            renderBotBubbleContents(existing.row._zkBubble, res, newOrigin, existing.row);
            updateTranscriptBotEntry(
              existing.row.getAttribute("data-card-id") || newOrigin.cardId,
              res,
              newOrigin,
            );
          }
          if (isPendingJob && !existing.polling && !existing.settled) {
            existing.polling = true;
            pollCloudAdvisorResult(
              res.cloud_job_token,
              existing.row,
              res.cloud_poll_after_ms,
              newOrigin,
            );
          }
          scrollRowIntoView(existing.row);
          return existing.row;
        }
      }
      if (targetRow && targetRow._zkBubble && targetRow.parentNode === msgListEl) {
        const prevCardId = targetRow.getAttribute("data-card-id") || "";
        if (newOrigin && newOrigin.cardId) {
          targetRow.setAttribute("data-card-id", newOrigin.cardId);
        }
        targetRow._zkCardOrigin = newOrigin;
        renderBotBubbleContents(targetRow._zkBubble, res, newOrigin, targetRow);
        if (prevCardId) {
          const bucket = lensTranscripts.get(getCurrentLensKey());
          if (bucket && Array.isArray(bucket.entries)) {
            for (let i = bucket.entries.length - 1; i >= 0; i -= 1) {
              if (bucket.entries[i] && bucket.entries[i].cardId === prevCardId) {
                bucket.entries[i].cardId = (newOrigin && newOrigin.cardId) || prevCardId;
                break;
              }
            }
          }
        }
        updateTranscriptBotEntry(
          targetRow.getAttribute("data-card-id") || (newOrigin && newOrigin.cardId) || "",
          res,
          newOrigin,
        );
        if (jid) {
          recoveredJobIds.add(jid);
          jobCardsByJobId.set(jid, {
            row: targetRow,
            origin: newOrigin,
            polling: isPendingJob,
            settled: !isPendingJob,
          });
        }
        if (isPendingJob) {
          pollCloudAdvisorResult(res.cloud_job_token, targetRow, res.cloud_poll_after_ms, newOrigin);
        } else if (res && res.cloud_cta && res.cloud_cta.kind === "tariff_changed") {
          refreshCloudStatus();
        }
        scrollRowIntoView(targetRow);
        return targetRow;
      }
      const addedRow = appendBotResponseBubble(res, newOrigin);
      if (jid) {
        recoveredJobIds.add(jid);
        jobCardsByJobId.set(jid, {
          row: addedRow,
          origin: newOrigin,
          polling: isPendingJob,
          settled: !isPendingJob,
        });
      }
      if (isPendingJob) {
        pollCloudAdvisorResult(res.cloud_job_token, addedRow, res.cloud_poll_after_ms, newOrigin);
      } else if (res && res.cloud_cta && res.cloud_cta.kind === "tariff_changed") {
        refreshCloudStatus();
      }
      return addedRow;
    }

    async function sendConfirmedCloudDiagnosis(
      cta,
      chosenTier,
      statusNoteEl,
      actionBtns,
      cardOrigin,
      sourceRow,
    ) {
      if (isLoggingOut || !cta || sending) return;
      if (
        cardOrigin &&
        (cardOrigin.sessionEpoch !== sessionEpoch ||
          cardOrigin.effectiveRole !== getEffectiveRole() ||
          cardOrigin.roleLens !== getActiveLensRole())
      ) {
        if (statusNoteEl) {
          statusNoteEl.textContent = "当前岗位视角或会话已切换，旧确认入口已失效，请重新提问。";
          statusNoteEl.classList.remove("hidden");
        }
        return;
      }
      if (
        selectedChannel === "local" ||
        (cardOrigin && (cardOrigin.forbidRemote || cardOrigin.forbidPaid)) ||
        (cta._orig_scope && (cta._orig_scope.forbid_remote || cta._orig_scope.forbid_paid))
      ) {
        if (statusNoteEl) {
          statusNoteEl.textContent = "当前已限制为本机直查或禁扣积分，未发起云端扣分请求。";
          statusNoteEl.classList.remove("hidden");
        }
        return;
      }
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
      const myEpoch = sessionEpoch;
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
            : cardOrigin && cardOrigin.origFilters
              ? { ...cardOrigin.origFilters }
              : ctx && typeof ctx.getFilters === "function"
                ? { ...(ctx.getFilters() || {}) }
                : {};
        const payload = {
          message: String(cta.original_message || ""),
          allow_llm_polish: false,
          advisor_channel: chosenTier === "expert" ? "cloud_expert" : "cloud_standard",
          trigger_source: "user_confirmed",
          confirm_token: token,
          confirm_message_id: String(cta.confirm_message_id || ""),
          chosen_tier: chosenTier,
          expected_config_version: Number(cta.expected_config_version) || 1,
        };
        if (cta.original_intent) payload.intent = String(cta.original_intent);
        if (cta.original_followup_focus) payload.followup_focus = String(cta.original_followup_focus);
        if (cta._orig_scope) payload.prev_scope = clonePlainObject(cta._orig_scope);
        if (cta.original_prev_intent) payload.prev_intent = String(cta.original_prev_intent);
        if (typeof cta.original_prev_turn_ts === "number" && cta.original_prev_turn_ts > 0) {
          payload.prev_turn_ts = cta.original_prev_turn_ts;
        }
        if (cta._orig_demo_role_focus) payload.demo_role_focus = cta._orig_demo_role_focus;
        if (cta._orig_role_lens) payload.role_lens = cta._orig_role_lens;
        const qs = buildQueryString(filters);
        const res = await api.post(`/api/workbench/advisor/chat${qs}`, payload);
        if (isLoggingOut || myReqSeq !== activeReqSeq || myEpoch !== sessionEpoch) {
          if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
          return;
        }
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        const newOrigin = makeCardOriginFromResponse(
          res,
          filters,
          payload,
          payload.advisor_channel,
          payload.role_lens || getActiveLensRole(),
        );
        if (res && res.cloud_cta && typeof res.cloud_cta === "object") {
          res.cloud_cta._orig_filters = filters;
          res.cloud_cta._orig_scope = payload.prev_scope;
          if (payload.demo_role_focus) res.cloud_cta._orig_demo_role_focus = payload.demo_role_focus;
          if (payload.role_lens) res.cloud_cta._orig_role_lens = payload.role_lens;
        }
        bindOrAppendChatResultCard(res, newOrigin, sourceRow);
      } catch (err) {
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        if (myReqSeq !== activeReqSeq || myEpoch !== sessionEpoch) return;
        if (Array.isArray(actionBtns)) {
          actionBtns.forEach((b) => {
            b.disabled = false;
          });
        }
        const errText = err && err.message ? err.message : String(err);
        if (statusNoteEl) {
          statusNoteEl.textContent = `发起失败：${errText}`;
          statusNoteEl.classList.remove("hidden");
        } else {
          appendErrorBubble(errText);
        }
      } finally {
        if (myReqSeq === activeReqSeq) {
          sending = false;
          if (sendBtnEl) sendBtnEl.disabled = false;
          if (inputEl) inputEl.focus();
        }
      }
    }

    async function sendQuestion(rawText, explicitIntent, followupFocus, sourceOrigin) {
      const text = String(rawText || "").trim();
      if (isLoggingOut || !text || sending) return;
      if (!isOpen) open();

      const isExplicitCardClick =
        sourceOrigin !== undefined && sourceOrigin !== null && !sourceOrigin.isStarter;
      if (isExplicitCardClick) {
        const chk = validateCardOrigin(sourceOrigin, true);
        if (!chk.ok) {
          appendErrorBubble(explainInvalidOrigin(chk.reason));
          return;
        }
      }

      const explicitUnlock = isExplicitRestrictionUnlockUtterance(text);
      const latestChk = validateCardOrigin(latestCardOrigin, true);
      const latestHasActiveLock = Boolean(
        latestChk.ok &&
          latestCardOrigin &&
          (latestCardOrigin.forbidRemote || latestCardOrigin.forbidPaid) &&
          !explicitUnlock,
      );
      const isExplicitNewTopic =
        !isExplicitCardClick &&
        (isExplicitTopicResetUtterance(text) ||
          (!latestHasActiveLock &&
            channelSwitchedSinceLatestCard &&
            !isManualFollowupUtterance(text)));

      let inheritedOrigin = null;
      if (isExplicitCardClick) {
        inheritedOrigin = sourceOrigin;
      } else if ((!sourceOrigin || !sourceOrigin.isStarter) && !isExplicitNewTopic && latestChk.ok) {
        inheritedOrigin = latestCardOrigin;
      }

      const myReqSeq = ++activeReqSeq;
      const myEpoch = sessionEpoch;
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
        const filters = isExplicitCardClick
          ? sanitizeCeilingFilters(sourceOrigin.origFilters)
          : ctx && typeof ctx.getFilters === "function"
            ? { ...(ctx.getFilters() || {}) }
            : {};
        const curTextDir = detectTextLocalOrFreeDirective(text);
        const cardClickLocal = Boolean(
          isExplicitCardClick && sourceOrigin && sourceOrigin.channel === "local",
        );
        const originForbidsRemote = Boolean(
          curTextDir.forbidRemote ||
            (!explicitUnlock &&
              (cardClickLocal || (inheritedOrigin && inheritedOrigin.forbidRemote))),
        );
        const originForbidsPaid = Boolean(
          originForbidsRemote ||
            curTextDir.forbidPaid ||
            (!explicitUnlock && inheritedOrigin && inheritedOrigin.forbidPaid),
        );
        const originForbidsPolish = Boolean(
          originForbidsPaid ||
            (!explicitUnlock && inheritedOrigin && inheritedOrigin.forbidPolish),
        );
        const effChannel = originForbidsRemote ? "local" : (selectedChannel || "auto");
        const payload = {
          message: text,
          allow_llm_polish:
            effChannel !== "local" &&
            !originForbidsRemote &&
            !originForbidsPaid &&
            !originForbidsPolish,
          advisor_channel: effChannel,
        };
        if (isExplicitCardClick) payload.origin_source = "card";
        if (explicitIntent) payload.intent = explicitIntent;
        if (followupFocus) payload.followup_focus = String(followupFocus);
        if (originForbidsRemote) payload.forbid_remote = true;
        if (originForbidsPaid) payload.forbid_paid = true;
        if (originForbidsPolish) payload.forbid_polish = true;
        if (inheritedOrigin) {
          payload.prev_intent = inheritedOrigin.intent;
          payload.prev_turn_ts = inheritedOrigin.turnTs;
          if (inheritedOrigin.queryScope) {
            payload.prev_scope = clonePlainObject(inheritedOrigin.queryScope);
            if (explicitUnlock) {
              payload.prev_scope.forbid_remote = false;
              payload.prev_scope.forbid_paid = false;
              payload.prev_scope.forbid_polish = false;
            }
          }
        }
        const lensRole = isExplicitCardClick
          ? sourceOrigin.roleLens || getActiveLensRole()
          : getActiveLensRole();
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
        } else if (isExplicitCardClick && sourceOrigin.selectedRoleLens) {
          payload.role_lens = sourceOrigin.selectedRoleLens;
        } else if (canSwitchRoleLens() && selectedRoleLens) {
          payload.role_lens = selectedRoleLens;
        }
        const qs = buildQueryString(filters);
        const res = await api.post(`/api/workbench/advisor/chat${qs}`, payload);
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        if (isLoggingOut || myReqSeq !== activeReqSeq || myEpoch !== sessionEpoch) return;
        const newOrigin = makeCardOriginFromResponse(
          res,
          filters,
          payload,
          effChannel,
          lensRole,
        );
        if (res && res.cloud_cta && typeof res.cloud_cta === "object") {
          res.cloud_cta._orig_filters = filters;
          res.cloud_cta._orig_scope = payload.prev_scope;
          if (payload.demo_role_focus) res.cloud_cta._orig_demo_role_focus = payload.demo_role_focus;
          if (payload.role_lens) res.cloud_cta._orig_role_lens = payload.role_lens;
        }
        bindOrAppendChatResultCard(res, newOrigin);
      } catch (err) {
        if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
        if (myReqSeq !== activeReqSeq || myEpoch !== sessionEpoch) return;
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
      clearBtn.addEventListener("click", () => {
        lensTranscripts.delete(getCurrentLensKey());
        renderWelcomeMessage();
      });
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
        } else if (ctx && typeof ctx.openMcpGuide === "function") {
          close();
          ctx.openMcpGuide();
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
      if (isLoggingOut) return;
      ensureMounted();
      isOpen = true;
      updateHeaderBadges();
      const openEpoch = sessionEpoch;
      const openRole = getEffectiveRole();
      const openLens = getActiveLensRole();
      refreshCloudStatus().then((applied) => {
        if (
          !applied ||
          isLoggingOut ||
          openEpoch !== sessionEpoch ||
          openRole !== getEffectiveRole() ||
          openLens !== getActiveLensRole() ||
          isRestrictedLensActive() ||
          getActiveLensRole() === "sales"
        ) {
          return;
        }
        if (cloudStatus && cloudStatus.activated && cloudStatus.eligible_for_cloud !== false) {
          recoverRecentCloudJobs();
        }
      });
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

    function beginLogout() {
      isLoggingOut = true;
      clearAllLensTranscripts();
      closeCloudModal();
      cloudStatusReqSeq += 1;
      cloudStatus = null;
      renderWelcomeMessage();
      renderCloudBar();
      close();
    }

    function init(options) {
      isLoggingOut = false;
      clearAllLensTranscripts();
      ctx = options || {};
      activeRole = getEffectiveRole();
      selectedRoleLens = "";
      ensureMounted();
      updateHeaderBadges();
      renderWelcomeMessage();
      syncThemeBrandAssets();
    }

    function resetCurrentLens() {
      lensTranscripts.delete(getCurrentLensKey());
      renderWelcomeMessage();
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
      if (changed) {
        clearAllLensTranscripts();
        closeCloudModal();
        cloudStatusReqSeq += 1;
        cloudStatus = null;
        sessionEpoch += 1;
        latestCardOrigin = null;
        lastTurnIntent = "";
        lastTurnTs = 0;
        lastTurnScope = null;
        activeReqSeq += 1;
        activePollSeq += 1;
        cancelAllJobPolls();
        renderCloudBar();
      }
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
      beginLogout,
      reset: resetCurrentLens,
      recoverJobs: recoverRecentCloudJobs,
      loadMoreJobs: () =>
        nextRecoveryCursor ? recoverRecentCloudJobs(nextRecoveryCursor) : Promise.resolve(),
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
