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
    byok_harness: { text: "自有大模型 · 工具查账", cls: "zk-eng-byok" },
  };

  // WO-60 智能工具查账（Harness）流式问答：单次 SSE 最长等待与心跳容错
  const HARNESS_STREAM_TIMEOUT_MS = 75000;
  const HARNESS_HISTORY_MAX_ITEMS = 12;
  const HARNESS_HISTORY_MAX_TURNS = 6;
  const HARNESS_HISTORY_MAX_CHARS = 1500;
  // 与服务端 advisor_harness.HARNESS_SUPPORTED_PROVIDERS 保持一致（Tool-Calling 协议已验证的供应商）
  const HARNESS_SUPPORTED_PROVIDERS = ["deepseek", "openai_compatible", "ollama_local"];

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
    let lastStatusDoneClock = 0;
    let lastDebitDoneClock = 0;
    let authoritativeWalletBalance = null;
    let nextRecoveryCursor = null;
    const activeJobPolls = new Map();
    const recoveredJobIds = new Set();
    const jobCardsByJobId = new Map();
    const inflightRecoveryByCursor = new Map();
    const rememberedJobOrigFilters = new Map();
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
      inflightRecoveryByCursor.clear();
      nextRecoveryCursor = null;
      lastStatusDoneClock = 0;
      lastDebitDoneClock = 0;
      authoritativeWalletBalance = null;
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

    function parseExplicitRestrictionUnlocks(rawTxt) {
      const s = String(rawTxt || "").trim();
      if (!s) {
        return { topicReset: false, unlockRemote: false, unlockPaid: false };
      }
      const topicReset = isExplicitTopicResetUtterance(s);
      let unlockRemote = false;
      let unlockPaid = false;
      const doubleNegAllowRe =
        /(?:并不是|并非|不是|也不是|并没有|并未|并不|没有)\s*(?:禁止|严禁|不让|不许|不准|不能|不允许|不可|不想|不愿|不愿意|不肯|不打算|舍不得|反对|拒绝|排斥)\s*(?:使用|调用|走|用|去)?\s*(?:上云|用云端|走云端|调云端|云端|云服务|联网|外发|外传|扣积分|扣分|花积分|花钱|付费|收费|分析|诊断)|不反对(?:用|走)?云端/g;
      const benignStyleNegRe =
        /(?:不用|不要|不必|无需|无须|毋须|毋需|别)(?:(?:写|说|讲|搞|弄|做|分析|诊断|展开|解释|介绍|描述)(?:得)?)?(?:太(?:长|复杂|啰嗦|详细|繁琐|多|细|深|慢)|多(?:说|讲|写|解释|废话)|展开|废话|啰嗦|客气|担心|怕|犹豫|顾虑|耽误(?:时间)?|磨蹭|等了?)/g;
      const frameTaintRe =
        /(?:说|说的|讲|讲的|提到|提示|意思|看来|说来|说明|意味着|认为|觉得|以为|听说|据说|据称|假如|如果|假设|要是|倘若|若是|万一|一旦|假使|设若|哪怕|就算|即使|除非|按理|照理|按常理|按规定|理论上|原则上|一般(?:来说|而言)|通常(?:来说|而言)|正常情况|照此|按你|照你|依你|据你|可能|好像|似乎|大概|也许|或许|应该|估计|恐怕|问(?:一下|下)?|询问|请教|咨询|确认(?:一下|下)|确认(?!(?:允许|可以|开启|启用|开放|恢复|同意|批准|准许|放开|解除))|核实(?:一下|下)?|打听|想知道|难道|莫非|凭什么|谁说|谁让|谁允许|谁同意)/;
      const negOrQRe =
        /(?:没有|没|未|并未|并不是|并非|不是|不许|不准|不能|不可|不允许|不让|不要|别|勿|莫|禁|甭|能否|能不能|可否|可不可以|可以吗|行吗|是否|是不是|行不行|好不好|对不对|有没有|难道|莫非|岂(?:非|不是|能|可)?|凭什么|谁说|谁让|谁允许|谁同意|哪有|怎么就|怎能|吗)/;
      const coordSplitRe =
        /[，,]+|(?:并且|而且|同时|以及|并(?=(?:也|都)?(?:可以|允许|开启|启用|开放|恢复|同意|批准|准许|放开|解除))|且(?=(?:也|都)?(?:可以|允许|开启|启用|开放|恢复|同意|批准|准许|放开|解除)))/;
      const tagQuestionRe =
        /(?:确认(?:一下|下)?|核实|确定|当真|真的|属实|算数|作数|靠谱|合规|违规|安全|放心|稳妥|有把握|把握吗|敢用|保证吗|真的假的|你说呢|你看呢|觉得呢|怎么样|咋样|同步|上传|外传|外发|泄露|外泄|允许吗|同意吗|批准吗|准话|ok\s*[吗吧?？]?|能行|行得通|阔以吗|中不中|要钱吗|收费吗|扣分吗|扣积分吗|扣多少|收多少|花多少|可以吗|行吗|好吗|成吗|妥吗|中吗|合适吗|对吗|是吗|没问题|对吧|是吧|行吧|好吧|成吧|妥吧|对不对|是不是|行不行|好不好|可不可以|能不能|成不成|妥不妥|算不算)/i;
      const imperativeContRe =
        /^(?:(?:那|那就|现在|咱们?|我们|请|麻烦|快|赶紧)?(?:帮我|替我|给我)?(?:继续|开始|查(?:一下|看|账)?|看(?:一下|看)?|算(?:一下)?|分析(?:一下)?|诊断(?:一下)?|跑(?:一下)?|执行|走起)(?:吧|呗|哈|呀|啊)?)$/;
      const bizQueryNounRe =
        /(?:销售|净销|毛销|毛利|利润|营收|营业额|库存|临期|效期|死货|缺货|应收|应付|欠款|回款|收款|返利|费用|成本|进价|门店|客户|超市|便利店|商行|商品|单品|品类|业务员|订单|退货|销退|动销|铺货|复购|流失|业绩|生意|账|原因|归因|建议|诊断|分析|排行|排名|预警|那.+呢)/;
      const unlockRemoteFullRe =
        /^(?:(?:我|本人|咱们?|我们))?(?:现在|这次|本轮|这轮|这回|今天|当前|接下来)?(?:(?:已经|已|明确|正式|坚决|再次|决定)\s*){0,3}(?:确认(?=(?:允许|可以|开启|启用|开放|恢复|同意|批准|准许|放开|解除)))?(?:现在|这次|本轮|这轮|这回|今天|当前|接下来)?(?:也|都)?(?:(?:允许|可以|开启|启用|开放|恢复|同意|批准|准许|放开)(?:你|系统|参谋)?(?:使用|调用|走|用|上)?(?:上云|走云端|用云端|调云端|云端(?:大模型|模型|分析|参谋|服务|模式|通道)?|联网|外传|外发|远端|远程|外部模型|专家(?:团|智囊|分析|诊断|模式)?)(?:限制|锁定|约束)?|解除(?:本机|本地|离线|断网|脱机|内(?:部)?网|零外传)(?:限制|锁定|约束|模式)?)(?:了|啦|哈)?$/;
      const unlockPaidFullRe =
        /^(?:(?:我|本人|咱们?|我们))?(?:现在|这次|本轮|这轮|这回|今天|当前|接下来)?(?:(?:已经|已|明确|正式|坚决|再次|决定)\s*){0,3}(?:确认(?=(?:允许|可以|开启|启用|开放|恢复|同意|批准|准许|放开|解除)))?(?:现在|这次|本轮|这轮|这回|今天|当前|接下来)?(?:也|都)?(?:(?:允许|可以|开启|启用|开放|恢复|同意|批准|准许|放开)(?:你|系统|参谋)?(?:使用|动用|消耗)?(?:扣积分|扣分|花积分|用积分|消费积分|动用积分|专家积分|积分|扣费|花钱|付费|收费|有偿(?:服务|模式|分析)?)(?:限制|锁定|约束)?|解除(?:禁扣|免扣|不扣分|零积分|零扣费|免费|积分)(?:限制|锁定|约束|模式)?)(?:了|啦|哈)?$/;
      const rawSents = s
        .split(/[。；;！!\n]+|(?<=[？?])/)
        .map((x) => String(x || "").trim())
        .filter(Boolean);
      rawSents.forEach((sent, idxSent) => {
        if (/[?？]/.test(sent) && !/[，,]/.test(sent)) return;
        let subseqQInvalid = false;
        for (let kNext = idxSent + 1; kNext < rawSents.length; kNext += 1) {
          const nxtS = rawSents[kNext];
          const nxtM = nxtS
            .replace(doubleNegAllowRe, " ")
            .replace(benignStyleNegRe, " ")
            .trim();
          if (!nxtM || imperativeContRe.test(nxtS)) continue;
          const isNxtQ =
            /[?？]/.test(nxtS) ||
            /[吗呢吧么不]$/.test(nxtS) ||
            negOrQRe.test(nxtM);
          if (tagQuestionRe.test(nxtM) || (isNxtQ && !bizQueryNounRe.test(nxtS))) {
            subseqQInvalid = true;
            break;
          }
        }
        if (subseqQInvalid) return;
        const segs = sent
          .split(coordSplitRe)
          .map((x) => String(x || "").trim())
          .filter(Boolean);
        if (!segs.length) return;
        const maskedSegs = segs.map((sg) =>
          sg.replace(doubleNegAllowRe, " ").replace(benignStyleNegRe, " ").trim(),
        );
        if (maskedSegs.some((ms) => ms && frameTaintRe.test(ms))) return;
        for (let idxS = 0; idxS < segs.length; idxS += 1) {
          const cl = segs[idxS];
          if (/[?？]/.test(cl) || /[吗呢吧么]$/.test(cl)) continue;
          const masked = maskedSegs[idxS];
          if (negOrQRe.test(masked) || masked.includes("不")) continue;
          let trailingInvalid = false;
          for (let jS = idxS + 1; jS < segs.length; jS += 1) {
            const tailC = segs[jS];
            const tailM = maskedSegs[jS];
            if (!tailM || imperativeContRe.test(tailC)) continue;
            const isTailQ =
              /[?？]/.test(tailC) ||
              /[吗呢吧么]$/.test(tailC) ||
              negOrQRe.test(tailM);
            if (
              tagQuestionRe.test(tailM) ||
              (isTailQ && !bizQueryNounRe.test(tailC))
            ) {
              trailingInvalid = true;
              break;
            }
          }
          if (trailingInvalid) continue;
          if (unlockRemoteFullRe.test(cl)) {
            unlockRemote = true;
          }
          if (unlockPaidFullRe.test(cl)) {
            unlockPaid = true;
          }
        }
      });
      return { topicReset, unlockRemote, unlockPaid };
    }

    function detectTextLocalOrFreeDirective(rawTxt) {
      const s = String(rawTxt || "").trim();
      if (!s) {
        return { forbidRemote: false, forbidPaid: false };
      }
      const unlocks = parseExplicitRestrictionUnlocks(s);
      const doubleNegRe =
        /(?:并不是|并非|不是|也不是|并没有|并未|并不|没有)\s*(?:不让|不要|不允许|不准|禁止|严禁|不能|不可|不想|不愿|不愿意|反对|拒绝)\s*(?:使用|调用|走|用|去)?\s*(?:上云|走云端|用云端|调云端|云端|云服务|联网|外传|外发|扣积分|扣分|花积分|花钱|付费|收费)|不反对(?:用|走)?云端/g;
      const benignStyleNegRe =
        /(?:不用|不要|不必|无需|无须|毋须|毋需|别)(?:(?:写|说|讲|搞|弄|做|分析|诊断|展开|解释|介绍|描述)(?:得)?)?(?:太(?:长|复杂|啰嗦|详细|繁琐|多|细|深|慢)|多(?:说|讲|写|解释|废话)|展开|废话|啰嗦|客气|担心|怕|犹豫|顾虑|耽误(?:时间)?|磨蹭|等了?)/g;
      const epistemicSymptomNegRe =
        /不(?:知道|清楚|明白|了解|懂|确定|晓得|赚钱|挣钱|拿货|进货|订货|要货|动销|回款|增长|达标|够卖)|(?:卖|销|铺|货发)不出去/g;
      const anotaModalRe =
        /(?:能不能|可不可以|是不是(?:可以|能)?|行不行|好不好|要不要)(?:先|就|只|暂时)?/g;
      const releasePhraseRe =
        /解除(?:本机|本地|离线|断网|脱机|内网|内部网|零外传)(?:限制|锁定|约束|模式)?/g;
      const localOnlyRe =
        /(?:只|仅|光|单|单就|就|纯|全|全部|所有|一切|统统|通通|一律|一概|必须|务必)(?:都|均|全|统统|通通|一律|一概)*(?:限|准|许|可|能|允许|限于|准许)?(?:用|走|看|查|要|在|留(?:在|于)?|放(?:在|到)?|锁(?:在)?|交(?:给|由)|跑(?:在)?|算|做)?(?:(?:咱们?|我们|我)(?:自己|自家)?的?|(?:自己|自家)的?)?(?:(?:这台|本台|当前|内部|公司(?:内部)?)(?:的)?(?:本地|本机|电脑|机器|设备|终端|主机|离线|断网|脱机|内(?:部)?网|局域网|单机)?|(?:本地|本机|电脑|机器|设备|终端|主机|离线|断网|脱机|内(?:部)?网|局域网|单机))(?:里|上|内|中)?(?:算|跑|查|看|做|运行|核算|计算|加总|汇总|统计|运算|分析|处理|完成|搞定|用)(?:账|数)?(?:就行|即可|就好)?|(?:只|仅|光|单|单就|全部|所有|一切|统统|通通|一律|一概|必须|务必)(?:都|均|全|统统|通通|一律|一概)*(?:限|准|许|可|能|允许|限于|准许|用|走|看|查|要|在|留(?:在|于)?|放(?:在|到)?|交(?:给|由)|跑(?:在)?)+(?:(?:咱们?|我们|我)(?:自己|自家)?的?|(?:自己|自家)的?)?(?:这台|本台|当前|内部|公司)?(?:本地|本机|电脑|机器|设备|终端|主机|离线|断网|脱机|内(?:部)?网|局域网|单机)|(?:(?:在|用|靠|拿|凭|交给|交由)(?:(?:咱们?|我们|我)(?:自己|自家)?的?|(?:自己|自家)的?)(?:这台|本台)?(?:电脑|机器|设备|终端|主机|本机|本地|内(?:部)?网|局域网)|(?:(?:咱们?|我们|我)?(?:自己|自家)的?(?:电脑|机器|设备|终端|主机|本机)|内部网|局域网|本地|本机|离线|断网|脱机|内网|单机))(?:里|上|内|中)?(?:直查|模式|运行|回答|核算|计算|加总|汇总|统计|运算|处理|分析|看账|算账|查账|查询|跑|算|查)(?:账|数)?(?:就行|即可|就好)?|公司内部(?:里|内)?(?:算|查|跑|加总|汇总|统计|处理|分析|转|流转)(?:就行|即可|就好)?|(?:所有|全部|一切)?(?:的)?(?:数据|账本|账目|台账|流水|明细|资料|信息)[^，,。；;！？!?\n]{0,10}(?:只|仅|全|全部|都|统统|通通|一律|一概)*(?:能|可|准|许)?(?:在|留(?:在)?|放(?:在)?|交(?:给|由))(?:(?:咱们?|我们|我)?(?:自己|自家)?的?)?(?:这台|本台)?(?:本地|本机|电脑|机器|设备|内(?:部)?网|局域网|公司)(?:里|上|内|中)?(?:转|流转|用|看|查|算|跑|加总|汇总|统计|运算|处理|分析)|(?:(?:所有|全部|一切)?(?:的)?(?:数据|账本|账目|台账|流水|明细|资料|信息)[^，,。；;！？!?\n]{0,10})?(?:(?:全部|全|都|统统|通通|一律|一概|只|仅)*(?:就在|留在|放在|存在|待在|保持在|锁在)|不出|别出|勿出|不离开|别离开)(?:(?:咱们?|我们|我)?(?:自己|自家)?的?)?(?:这台|本台|本)?(?:本地|本机|电脑|机器|设备|终端|主机|内(?:部)?网|局域网|公司|店)(?:里|上|内|中)?(?:门)?|(?:不要|别|不|严禁|禁止|不许|不准|不得|不能|请勿|切勿|勿|甭)(?:(?:往外|向外|对外)(?:面|头|边)?(?:发|传|送|流|露|弄|搬|导)|外发|外传|上传|上网|联网|上外网|出本机|出本地|出内网|出公司)|看本机数字就行|零外传/;
      const preNegRe =
        /(?:严禁|禁止|禁|绝不|决不|绝对不|千万别|千万不|万万不|请勿|切勿|勿|莫(?!非)|甭|(?:没有|没|未|并未|并非|不是)(?:允许|同意|授权|批准|准许)|不要|别|不许|不准|不得|不能|不可|不可以|不允许|不让|不(?:太|大|怎么|很|甚)?(?:想|希望|愿|愿意|打算|准备|考虑|肯|接受|同意|赞成)|没(?:有)?(?:打算|准备|考虑|(?:什么|啥)?(?:必要|理由|意义))|有(?:什么|啥)(?:必要|意义|理由)|(?:干嘛|何必|凭什么|凭啥)(?:非要|非得|要)?|谁(?:要|想|稀罕|愿意)|(?:上|走|用|连)(?:什么|啥|哪门子)云|扣(?:什么|啥|哪门子)(?:积分|分)|不干|不弄|不搞|舍不得|不划算|不值得?|划不来|犯不上|不费(?:这个)?心|不宜|不适合|不合适|不太合适|不太妥|不靠谱|不需要|没必要|用不着|犯不着|(?:暂时|目前|现在|眼下)?用不上|拒绝|不用|无需|无须|毋须|毋需|不必了?|大可不必|多此一举|省省(?:吧)?|歇着(?:吧)?|歇歇(?:吧)?|免得|省得|(?:就)?别提了?|别了(?:吧|哈|呀|啊)?|(?<!特)(?<!分)(?<!区)(?<!识)(?<!判)(?<!级)(?<!类)(?<!个)(?<!性)(?<!差)别[\u4e00-\u9fff]{1,5}|打住|叫停|喊停|到此为止|(?:先|暂且|暂时)?不(?:谈|提|聊|议|碰)(?:这个|这事|此事|它|了)?|(?:先|暂(?:时|且)?|目前|眼下)?(?:放一放|缓一缓|搁一搁|搁置|暂缓|延后|推后)|(?:以后|改天|下次|回头|晚点|过阵子|等(?:一等|会儿?|以后))?再说(?:吧|哈)?|(?:预算|经费|资金)[^，,。；;！？!?\n]{0,6}(?:不够|不足|没批|砍了|砍掉|已经砍|卡住|有限|紧张|没了|没有)|没(?:有)?(?:这个|这笔)?预算|(?:真)?没钱|钱不够|(?:老板|领导|财务|总部|上面)[^，,。；;！？!?\n]{0,6}(?:不点头|不同意|不答应|不松口|不让|不批|过不了|走不通|通不过|卡住)|走不通|行不通|搞不定|冒(?:不起)?这个险|不想冒(?:这个)?险|风险太(?:大|高)|不敢(?:用|上|走|试|弄|搞)?|打消[^，,。；;！？!?\n]{0,6}(?:念头|想法|主意|打算|计划)|死了?(?:这条)?心|趁早(?:放弃|算了|打住)|(?:这事儿?|此事|那事儿?)?(?:黄了|吹了|凉了|泡汤了?|告吹了?)|不批|没批|未批|不给批|不准批|不予批准|批不下来|通不过|过不了|驳回|否了|否决|卡住了?|想都别想|别想|甭想|休想|没门|门儿?都没(?:有)?|没戏|不作数|绝无可能|不可能|不(?:往外|向外|对外|上|走|用|调|连|发|传|出|给|送|让|扣|花|动|收|付|耗|消|离开))/;
      const postNegRe =
        /(?:不行|不好|不可|不可以|不妥|不太妥|不合适|不太合适|不靠谱|不适合|不现实|不允许|不准|不得|不能|不要|不需要|没必要|用不上|不考虑|不干|不划算|不值得?|划不来|犯不上|不必了?|大可不必|多此一举|不用了?|别了|别弄了?|别搞了?|别折腾了?|别费劲了?|别费心了?|省省(?:吧)?|歇着(?:吧)?|打住|叫停|喊停|到此为止|先不谈|不谈了?|先不提|不提了?|不聊这个|先放一放|放一放|先缓一缓|缓一缓|搁置|暂缓|再说吧|预算不够|预算不足|砍掉了?|走不通|行不通|不点头|不敢用|打消[^，,。；;！？!?\n]{0,6}(?:念头|想法|主意|打算|计划)|死了?(?:这条)?心|黄了|吹了|凉了|泡汤了?|告吹了?|不批|没批|未批|不给批|不予批准|批不下来|通不过|过不了|驳回|否了|否决|想都别想|别想|甭想|休想|没门|门儿?都没(?:有)?|没戏|不作数|绝无可能|不可能|不接受|不同意|不赞成|免了|免谈|免提|算了|就算了|省了|罢了|拉倒|作罢|别提了?)(?:的|吧|哈|呀|啊|了)?$/;
      const postDismissRe =
        /(?:免了|免谈|免提|算了|就算了|省了|省省(?:吧)?|歇着(?:吧)?|罢了|拉倒|作罢|不必了?|大可不必|多此一举|想都别想|别想|甭想|休想|没门|门儿?都没(?:有)?|没戏|不作数|别提了?|别了|打住|叫停|喊停|到此为止|先不谈|不谈了?|先不提|不提了?|不聊这个|先放一放|放一放|先缓一缓|缓一缓|搁置|暂缓|再说吧|打消[^，,。；;！？!?\n]{0,6}(?:念头|想法|主意|打算)|黄了|吹了|凉了|泡汤了?|告吹了?|不批|没批|未批|不予批准|批不下来|走不通|行不通|驳回|否决)(?:吧|哈|呀|啊|了)?$/;
      const refusalCommentPredRe =
        /(?:免了|免谈|免提|算了|就算了|省了|省省(?:吧)?|歇着(?:吧)?|歇歇(?:吧)?|罢了|拉倒|作罢|不必了?|大可不必|多此一举|不用了?|用不上|不考虑|不干|不行|不好|不可|不可以|不妥|不太妥|不合适|不太合适|不靠谱|不允许|不准|不得|不能|不要|不需要|没必要|用不着|犯不着|犯不上|不弄|不搞|不费(?:这个)?心|不划算|不值得?|划不来|舍不得|拒绝|别提了?|别了(?:吧|哈|呀|啊)?|(?<!特)(?<!分)(?<!区)(?<!识)(?<!判)(?<!级)(?<!类)(?<!个)(?<!性)(?<!差)别[\u4e00-\u9fff]{1,5}|甭[\u4e00-\u9fff]{1,5}|打住|叫停|喊停|到此为止|(?:先|暂且|暂时)?不(?:谈|提|聊|议|碰)(?:这个|这事|此事|它|了)?|(?:先|暂(?:时|且)?|目前|眼下)?(?:放一放|缓一缓|搁一搁|搁置|暂缓|延后|推后)|(?:以后|改天|下次|回头|晚点|过阵子|等(?:一等|会儿?|以后))?再说(?:吧|哈)?|(?:预算|经费|资金)[^，,。；;！？!?\n]{0,6}(?:不够|不足|没批|砍了|砍掉|已经砍|卡住|有限|紧张|没了|没有)|没(?:有)?(?:这个|这笔)?预算|(?:真)?没钱|钱不够|(?:老板|领导|财务|总部|上面)[^，,。；;！？!?\n]{0,6}(?:不点头|不同意|不答应|不松口|不让|不批|过不了|走不通|通不过|卡住)|走不通|行不通|搞不定|冒(?:不起)?这个险|不想冒(?:这个)?险|风险太(?:大|高)|不敢(?:用|上|走|试|弄|搞)?|打消[^，,。；;！？!?\n]{0,6}(?:念头|想法|主意|打算|计划)|死了?(?:这条)?心|趁早(?:放弃|算了|打住)|(?:这事儿?|此事|那事儿?)?(?:黄了|吹了|凉了|泡汤了?|告吹了?)|不批|没批|未批|不给批|不准批|不予批准|批不下来|通不过|过不了|驳回|否了|否决|卡住了?|想都别想|别想|甭想|休想|没门|门儿?都没(?:有)?|没戏|不作数|绝无可能|不可能|不接受|不同意|不赞成)/;
      const ledgerSymptomOrQueryRe =
        /(?:销售|净销|毛销|毛利|利润|营收|营业额|生意|业绩|动销|铺货|复购|流失|回款|收款|欠款|应收|应付|库存|临期|效期|死货|缺货|销量|单量|订单|开单|出货|退货|销退|返利|进价|成本|门店|超市|便利店|商行|单品|商品|品类|业务员|卖得|卖不|为什么|为啥|怎么提升|有什么建议|有何建议|如何提升)/;
      const remoteConceptRe =
        /(?:上云|(?:上|走|用|连)(?:什么|啥|哪门子)云|连云(?:端|上)?|走云端?|用云端?|调云端?|在云(?:端|上)(?:处理|算|跑|查|分析)?|云端(?:的)?(?:大模型|模型|处理|分析|参谋|服务|东西|接口|算力|平台|系统|这事|这块|的事|模式|通道)?|云(?:服务|平台|参谋|模型|接口|上|会诊|这块|这事|这头|那边|方面|模式|通道)|联网|上网|连网|走网络|上外网|连外网|外网|公网|互联网|因特网|外发|外传|外送|上传|第三方|(?:外部|外边|外面|外头|第三方|公网|外网|互联网|因特网|网上|网络|线上|在线|云端|云上|云|远端|远程|海外|境外|国外)(?:上|里|边|面|头)?(?:的)?(?:大模型|模型|AI|ai|人工智能|服务商|平台|服务|接口|API|api|系统|服务器|网络|算力|通道|参谋|助手|东西)|发往外(?:部|面|边|头)|调外(?:部|面|边|头)|(?:远端|远程)|离开(?:(?:咱们?|我们|我)?(?:自己|自家)?的?)?(?:这台|本台)?(?:电脑|机器|设备|终端|本机|本地|内(?:部)?网|局域网|公司)|(?:拿出|搬出|带出|传出|发出|流出|出)(?:这台|本台)?(?:机器|电脑|设备|终端|本机|本地|内(?:部)?网|公司)(?:门)?|(?:往外|向外|对外)(?:面|头|边)?(?:发|传|送|流|露|弄|搬|导)(?:去)?|(?:发|传|送|上传|提交|同步|交给|弄|搬|导|放)(?:到|给|往|向|至)?(?:云(?:端|上)?|外网|公网|网上|第三方|外部|外边|外面|外头)(?:去)?|(?:数据|账本|账目|台账|流水|明细|隐私|资料|信息)[^，,。；;！？!?\n]{0,14}?(?:(?:往外|向外)(?:面|头|边)?(?:发|传|送|弄|搬|导)|传出去|发出去|送出去|流出去|弄到外(?:面|头|边)|交给外|给外人|给别人|给外部|给第三方|上网|上传|离开公司|(?:拿出|带出|出)(?:这台|本台)?(?:机器|电脑|设备|本机|本地|公司)(?:门)?))/;
      const zeroCreditRe =
        /(?:零积分|0积分|0费用|零费用|免费(?:模式|版|通道)?|(?:这单|这次|本轮|本次|这条)(?:要|走|用)?免费|不要钱)/;
      const paidConceptRe =
        /(?:积分|参谋分|扣分|扣(?:什么|啥|哪门子)(?:积分|分)|扣费|付费|收费(?:服务|功能|模式|分析|通道)?|有偿(?:服务|模式|分析)?|(?:扣|花|耗|动|动用|消费|消耗)(?:掉)?(?:我(?:们)?|咱们?|账号|账户|账上|公司)?(?:里|上|中|内)?(?:的)?(?:参谋)?(?:积分|点数|分|额度|余额)|(?:我(?:们)?|咱们?|账号|账户|账上)(?:里|上|中|内)?的(?:参谋)?(?:积分|点数|分|额度|余额)|(?:花|掏|扣|动|动用|收|付|消费|消耗|用掉|支出)(?:我的|咱们?|账户|账上|公司|一[分毛块]|半[分毛个])?(?:钱|分文|余额|额度|费用|开销))/;
      const moneyObjRe = /(?:钱|分文|余额|额度|费用|开销|积分|参谋分|点数|(?:我(?:们)?|咱们?|账户|账号)(?:里|上)?的?分)/;

      let hitRemote = false;
      let hitPaid = false;
      const evalClauses = [];
      s.split(/[。；;！!\n]+/).forEach((rawSentBlk) => {
        const sBlk = String(rawSentBlk || "").trim();
        if (!sBlk) return;
        const sentClauses = sBlk
          .split(/[，,？?]+/)
          .map((x) => String(x || "").trim())
          .filter(Boolean);
        evalClauses.push(...sentClauses);
        for (let i = 1; i < sentClauses.length; i += 1) {
          const curRaw = sentClauses[i];
          const curClean = curRaw
            .replace(doubleNegRe, " ")
            .replace(benignStyleNegRe, " ")
            .trim();
          if (!curClean) continue;
          if (
            ledgerSymptomOrQueryRe.test(curClean) ||
            /(?:能不能|可不可以|是不是(?:可以|能)?|行不行|好不好|要不要)/.test(curClean) ||
            /[吗么]$/.test(curRaw)
          ) {
            continue;
          }
          if (!refusalCommentPredRe.test(curClean)) continue;
          for (let j = i - 1; j >= 0; j -= 1) {
            const prevClean = sentClauses[j].replace(doubleNegRe, " ").trim();
            if (!prevClean) continue;
            const hasTopicConcept =
              remoteConceptRe.test(prevClean) ||
              paidConceptRe.test(prevClean) ||
              moneyObjRe.test(prevClean);
            if (!hasTopicConcept) {
              continue;
            }
            evalClauses.push(`${prevClean} ${curRaw}`);
          }
        }
      });
      evalClauses.forEach((rawCl) => {
        const cl = String(rawCl || "").replace(doubleNegRe, " ").trim();
        if (!cl) return;
        const localProbe = cl.replace(releasePhraseRe, " ");
        if (localOnlyRe.test(localProbe)) {
          hitRemote = true;
        }
        const clClean = cl
          .replace(epistemicSymptomNegRe, " ")
          .replace(benignStyleNegRe, " ")
          .trim();
        if (zeroCreditRe.test(clClean)) {
          hitPaid = true;
        }
        const negProbe = clClean.replace(anotaModalRe, " ").trim();
        const hasNeg = preNegRe.test(negProbe) || postNegRe.test(negProbe);
        if (hasNeg) {
          if (remoteConceptRe.test(clClean)) {
            hitRemote = true;
          }
          if (
            paidConceptRe.test(clClean) ||
            (postDismissRe.test(negProbe) && moneyObjRe.test(clClean))
          ) {
            hitPaid = true;
          }
        }
      });
      return {
        forbidRemote: !unlocks.unlockRemote && hitRemote,
        forbidPaid: !unlocks.unlockPaid && hitPaid,
      };
    }

    function isManualFollowupUtterance(rawTxt) {
      const s = String(rawTxt || "").trim();
      if (!s) return false;
      if (isExplicitTopicResetUtterance(s)) return false;
      if (
        /^(?:那(?!么)|它|另外|还有|再看看|接着|继续|顺着|展开|详细|再说说|多说点|多讲|照旧|具体呢|然后呢|下一步|沿用|照着|接上文|就着|延续|同一家|还是这家)/.test(
          s,
        )
      ) {
        return true;
      }
      if (
        /(?:展开|详细|具体|深入|再|多)(?:说说|说点|讲讲|讲两句|聊聊|分析|看看)|(?:接着|继续|顺着|基于|按|沿用|照着|照旧|就着)(?:刚才|上面|上一轮|前一条|前面|上文)?|(?:刚才|刚说的)(?:说的|讲的|那条|那个|那家|的话)|同一家(?:店|门店|超市|客户)?|还是(?:原来)?(?:这家|那家|那个)(?:店|门店|超市|客户)?/.test(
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

    function isMembershipMcpMode(status) {
      const st = status || cloudStatus;
      return Boolean(
        st &&
          typeof st === "object" &&
          st.expert_membership &&
          typeof st.expert_membership === "object",
      );
    }

    function renderWelcomeDom() {
      if (!msgListEl) return;
      msgListEl.replaceChildren();
      const role = getActiveLensRole();
      const roleLbl = ROLE_LABELS[role] || role;
      const canFin = roleCanFinance(role);
      const harnessReady = Boolean(cloudStatus && cloudStatus.byok_harness_enabled);
      const mem = cloudStatus && cloudStatus.expert_membership ? cloudStatus.expert_membership : null;
      const mcpMounted = Boolean(mem && mem.mcp_mounted);

      const row = el("div", "zk-msg zk-msg-bot zk-msg-welcome");
      const avWrap = el("div", "zk-msg-av");
      avWrap.appendChild(makeAvatarImg("zk-av-img", 30));
      row.appendChild(avWrap);

      const bubble = el("div", "zk-bubble zk-bubble-bot is-conv-bubble");
      const meta = el("div", "zk-b-meta");
      meta.appendChild(el("span", "zk-b-name", "啄客AI 参谋"));
      meta.appendChild(
        el(
          "span",
          isOfflineStandalone()
            ? "zk-b-eng zk-eng-demo"
            : harnessReady
              ? "zk-b-eng zk-eng-byok"
              : "zk-b-eng zk-eng-sql",
          isOfflineStandalone()
            ? "离线体验模式"
            : harnessReady
              ? "自有大模型 · 工具查账"
              : "本机账本直查",
        ),
      );
      if (mcpMounted) {
        meta.appendChild(el("span", "zk-b-mcp-pill", "专家会员 MCP 已挂载"));
      }
      bubble.appendChild(meta);

      const introText = harnessReady
        ? `你好！我是你的快消经营参谋（当前：${roleLbl}视角）。已连接本机只读账本${mcpMounted ? "与新经销专家会员 MCP" : ""}，你可以像平时聊天一样直接问我任何生意问题，也可以点下面试试：`
        : `你好，现在按【${roleLbl}】视角帮你看账。账本数字全部只读实查，缺数据直说“待核”。可以直接打字问我，或点下面常见问题：`;
      bubble.appendChild(el("p", "zk-b-text zk-conv-p", introText));

      const starterPrompts = [
        {
          label: "现在公司最大的问题是什么",
          prompt: mcpMounted
            ? "现在公司最大的问题是什么？结合新经销专家方法论帮我诊断一下"
            : "现在最要紧的风险有哪些，哪几件要先处理？",
          intent: "alerts",
        },
        canFin
          ? {
              label: mcpMounted ? "算单店保本线与倒挂亏钱品" : "看毛利盈亏与倒挂商品",
              prompt: mcpMounted
                ? "帮我查一下当前毛利和倒挂亏损商品，并用专家方法算算单店保本线怎么调整"
                : "这段时间赚了多少毛利、毛利率怎么样？对比上月差在哪？",
              intent: "margin_waterfall",
            }
          : {
              label: "哪些品好卖、哪些老店停购",
              prompt: "最近哪些商品最好卖，哪些重点老店停购了需要回访？",
              intent: "top_products_customers",
            },
        {
          label: "哪些客户和商品退货最严重",
          prompt: "帮我查查最近退货金额和退货率最高的客户与商品，原因出在哪？",
          intent: "overview",
        },
        {
          label: "查积压库存与效期待核项",
          prompt: "仓库里有哪些积压卖不动的货，库存效期覆盖情况怎么样？",
          intent: "inventory_expiry",
        },
      ];

      const chipRow = el("div", "zk-chip-row");
      starterPrompts.forEach((ch) => {
        const b = el("button", "zk-chip", ch.label);
        b.type = "button";
        b.addEventListener("click", () => {
          const liveHarness = Boolean(cloudStatus && cloudStatus.byok_harness_enabled);
          sendQuestion(ch.prompt, liveHarness ? "" : ch.intent, "", { isStarter: true });
        });
        chipRow.appendChild(b);
      });
      bubble.appendChild(chipRow);

      row.appendChild(bubble);
      msgListEl.appendChild(row);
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
      renderWelcomeDom();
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

    function appendTraceDetails(hostNode, toolTrace) {
      const traceArr = Array.isArray(toolTrace) ? toolTrace : [];
      const traceItems = traceArr.filter((t) => t && typeof t === "object");
      if (!traceItems.length) return 0;
      const traceBox = document.createElement("details");
      traceBox.className = "zk-trace-box";
      const traceSummary = document.createElement("summary");
      traceSummary.className = "zk-trace-summary";
      const traceOk = traceItems.filter((t) => t.ok !== false).length;
      traceSummary.appendChild(
        el("span", "zk-trace-title", `本轮工具查账 ${traceItems.length} 步`),
      );
      traceSummary.appendChild(
        el(
          "span",
          "zk-trace-meta",
          `成功 ${traceOk} · 未执行 ${traceItems.length - traceOk} · 点击展开`,
        ),
      );
      traceBox.appendChild(traceSummary);
      const traceList = el("ul", "zk-trace-list");
      traceItems.forEach((t) => {
        const li = el("li", `zk-trace-item${t.ok === false ? " is-failed" : ""}`);
        const itemHead = el("div", "zk-trace-item-head");
        itemHead.appendChild(el("span", "zk-trace-step", t.label || t.tool || "查账步骤"));
        const durMs = Number(t.duration_ms);
        itemHead.appendChild(
          el("span", "zk-trace-dur", Number.isFinite(durMs) ? `${Math.max(0, Math.round(durMs))}ms` : ""),
        );
        li.appendChild(itemHead);
        if (t.summary) {
          li.appendChild(el("div", "zk-trace-sum", t.summary));
        }
        const argPairs = Object.keys(t.args || {})
          .filter((k) => {
            const v = t.args[k];
            return v !== null && v !== undefined && v !== "";
          })
          .map((k) => {
            const v = t.args[k];
            return `${k}=${Array.isArray(v) ? v.join("/") : String(v)}`;
          });
        if (argPairs.length) {
          li.appendChild(el("div", "zk-trace-args", argPairs.join(" · ")));
        }
        traceList.appendChild(li);
      });
      traceBox.appendChild(traceList);
      hostNode.appendChild(traceBox);
      return traceItems.length;
    }

    function provenanceReasonText(code) {
      const labels = {
        ungrounded_number: "数字未通过账本核对",
        ungrounded_claim_number: "数字未通过账本核对",
        cn_quantity: "中文数量表述未通过账本核对",
        false_zero: "缺失数据不得补零",
        false_all_clear: "存在活跃风险或待核项，已拦截无风险表述",
        invalid_evidence_path: "证据路径未通过校验",
        ambiguous_evidence_ref: "证据引用存在歧义",
        missing_evidence_refs: "缺少结构化证据引用",
        duplicate_evidence_ref: "证据引用重复",
        duplicate_field_evidence_ref: "现场证据引用重复",
        invalid_claims_contract: "结构化结论格式未通过校验",
        cross_domain: "证据类型与结论不匹配",
        cross_entity: "证据对象与结论不匹配",
        cross_period: "证据账期与结论不匹配",
        cross_metric: "证据指标与结论不匹配",
        cross_unit: "证据单位与结论不匹配",
        cross_role: "证据岗位视角不匹配",
        cross_tenant: "证据租户边界不匹配",
        cross_user: "证据用户边界不匹配",
        cross_epoch: "证据版本批次不匹配",
        causal_overclaim: "因果判断缺少现场证据",
        causal_claim_requires_field_evidence: "因果结论缺少现场确认证据",
        causal_claim_requires_hypothesis: "因果推断须按待验证假设表述",
        high_impact_preconditions: "高影响建议缺少证据或前置条件",
        high_impact_claim_kind: "高影响动作须归入可选行动建议",
        missing_high_impact_preconditions: "高影响动作缺少红线或前置条件核验",
        missing_bundle_margin_scenario: "组合销售缺少确定性组合毛利测算",
        missing_sku_clearance_exemption: "单品清退缺少五项豁免核验",
        missing_sku_clearance_evidence: "单品清退缺少独立豁免账本证据",
        role_forbidden: "岗位口径未通过复核",
        company_rule_conflict: "公司红线未通过复核",
        output_safety_rejected: "输出未通过岗位口径与公司规则复检",
        remote_unavailable: "远端专家暂不可用，已使用本地算子",
        invalid_response: "远端专家返回未通过校验，已使用本地算子",
        response_timeout: "自配模型响应超时",
        tools_unavailable: "查账工具暂不可用",
        tool_unavailable: "查账工具当前不可用",
        tool_failed: "查账工具执行失败",
        invalid_arguments: "工具参数未通过契约校验",
        insufficient_data: "本轮前置账本证据不足",
        insufficient_cost_evidence: "自费投入或费用凭证证据不足",
        insufficient_benefit_evidence: "增量收益或成本证据不足",
        duplicate_call: "同参数工具调用已去重复用",
        empty_harness_result: "自配模型未返回有效结论",
        invalid_query_plan: "查询计划未通过安全校验",
        harness_fallback: "已回退同模式查账摘要",
        permission_denied: "当前岗位无权执行",
        call_budget_exceeded: "本轮工具调用已达上限",
        zero_egress_blocked: "零外传模式已拦截",
        ledger_first_required: "需先查本机账本再调用专家诊断",
        revoked_card_masked: "已撤回知识卡引用已移除并遮蔽数值",
        invalid_citation_masked: "无效证据引用已移除并遮蔽数值",
        ungrounded_number_masked: "未核对数值已原位替换为待核",
        false_zero_clause_pending: "缺口字段零值表述已改写为待核",
        adoption_unconfirmed: "最终采用情况待确认",
        unconfigured: "配置待核",
      };
      const key = String(code || "");
      if (!key || key === "none") return "";
      return labels[key] || "待核";
    }

    function provenanceAdoptionText(value) {
      return value === true ? "已采用" : value === false ? "未采用" : "采用待确认";
    }

    function provenanceUnusedReasonText(code, subject) {
      const key = String(code || "");
      if (!key) return "";
      if (key === "not_referenced_by_final_claims") return `${subject}结果未被最终回答引用`;
      if (key === "adoption_unconfirmed") return `${subject}结果采用情况待确认`;
      if (key === "tool_execution_failed") return `${subject}未成功执行，结果未采用`;
      if (key === "no_applicable_knowledge") return `${subject}暂无适用知识`;
      return provenanceReasonText(key);
    }

    function provenanceSourceText(item) {
      const source = String((item && item.source) || "");
      const fallback = String((item && item.fallback_reason) || "");
      if (source === "remote_expert_mcp") return "远端专家";
      if (source === "local_expert_operator") {
        return `本地算子${fallback && fallback !== "none" ? " · 已降级" : ""}`;
      }
      if (source === "mixed") return "远端专家 + 本地算子";
      if (source === "not_executed") return "来源未执行";
      if (source === "local_knowledge_library") return "本机知识库";
      if (source === "local_deterministic_tool") return "本机只读工具";
      return "来源待核";
    }

    function harnessValidationState(validation) {
      const value = validation && typeof validation === "object" ? validation : {};
      const keys = ["numbers", "role", "company_rules", "sources"];
      if (keys.some((key) => value[key] === "failed")) return "failed";
      return keys.every((key) => value[key] === "passed") ? "passed" : "incomplete";
    }

    function harnessProvenanceBadge(data) {
      const p = data && data.answer_provenance;
      if (!p || typeof p !== "object") return "自有大模型 · 工具查账";
      const noTools = p.execution_status === "no_tools_executed";
      const validationState = harnessValidationState(p.validation);
      if (p.final_disposition === "blocked") {
        return noTools ? "自有大模型 · 本轮未查账 · 安全终止" : "自有大模型 · 安全终止";
      }
      if (validationState === "failed") {
        return noTools
          ? "自有大模型 · 本轮未查账 · 复核未通过"
          : "自有大模型 · 查账兜底 · 复核未通过";
      }
      if (p.execution_status === "tools_failed" || p.execution_status === "blocked") {
        return "自有大模型 · 查账未完成";
      }
      if (p.final_disposition === "fallback") {
        return noTools
          ? "自有大模型 · 本轮未查账 · 业务降级"
          : "自有大模型 · 查账兜底 · 业务降级";
      }
      if (noTools) return "自有大模型 · 本轮未查账";
      if (validationState !== "passed") return "自有大模型 · 已查账 · 校验未完成";
      return "自有大模型 · 已查账 · 校验通过";
    }

    function appendExpertProvenanceStatus(hostNode, provenance) {
      const expert = provenance && provenance.expert;
      if (!expert || (!expert.mounted && !expert.executed)) return;
      const statusText =
        `专家：${expert.mounted ? "已挂载" : "未挂载"} · ` +
        `${expert.executed ? "已执行" : "未执行"} · ` +
        `${provenanceAdoptionText(expert.used_in_final_answer)} · ` +
        `${expert.validation_status === "passed" ? "校验通过" : expert.validation_status === "failed" ? "校验未通过" : "未校验"}`;
      const tools = Array.isArray(provenance.tools) ? provenance.tools : [];
      const expertTool =
        expert.source === "mixed"
          ? null
          : tools.find((item) => item && String(item.tool || "").indexOf("expert_mcp_") === 0);
      const sourceText = expert.executed
        ? provenanceSourceText(expertTool || { source: expert.source })
        : "来源未执行";
      const notes = [];
      const fallbacks = Array.isArray(expert.fallback_reasons) ? expert.fallback_reasons : [];
      fallbacks.forEach((code) => {
        const label = provenanceReasonText(code);
        if (label && notes.indexOf(label) < 0) notes.push(label);
      });
      if (expert.executed && expert.used_in_final_answer === false) {
        notes.push("专家结果未被最终回答引用");
      } else if (expert.executed && expert.used_in_final_answer !== true) {
        notes.push("专家结果采用情况待确认");
      }
      hostNode.appendChild(
        el(
          "div",
          "zk-b-mcp-pill zk-provenance-expert",
          [statusText, sourceText, ...notes].filter(Boolean).join(" · "),
        ),
      );
    }

    function appendProvenanceRefs(hostNode, refs) {
      const seen = new Set();
      (Array.isArray(refs) ? refs : []).forEach((ref) => {
        if (!ref || !ref.json_path) return;
        const key = `${ref.tool || ""}:${ref.json_path}`;
        if (seen.has(key)) return;
        seen.add(key);
        const sourceMeta = [ref.card_id, ref.source_ref, ref.license_ref].filter(Boolean).join(" · ");
        hostNode.appendChild(
          el(
            "div",
            "zk-trace-args",
            `证据：${ref.tool || "工具待核"} · ${ref.json_path}${sourceMeta ? ` · ${sourceMeta}` : ""}`,
          ),
        );
      });
    }

    function appendProvenanceDetails(hostNode, data) {
      const p = data && data.answer_provenance;
      if (!p || typeof p !== "object") return;
      const box = document.createElement("details");
      box.className = "zk-trace-box zk-provenance-box";
      const summary = document.createElement("summary");
      summary.className = "zk-trace-summary";
      summary.appendChild(el("span", "zk-trace-title", "结论 → 证据 → 工具/知识来源"));
      summary.appendChild(el("span", "zk-trace-meta", "点击展开"));
      box.appendChild(summary);

      const executionText =
        p.execution_status === "no_tools_executed"
          ? "本轮未查账"
          : p.execution_status === "tools_failed"
            ? "本轮查账未成功"
            : p.execution_status === "blocked"
              ? "本轮已安全终止"
              : "本轮已执行查账";
      box.appendChild(el("div", "zk-trace-sum", executionText));
      const validationState = harnessValidationState(p.validation);
      const validationText =
        validationState === "failed"
          ? "最终校验未通过"
          : validationState === "passed"
            ? "最终校验通过"
            : "最终校验未完成";
      box.appendChild(el("div", "zk-trace-sum", validationText));
      (Array.isArray(p.reason_codes) ? p.reason_codes : []).forEach((code) => {
        const reasonLabel = provenanceReasonText(code);
        if (reasonLabel) box.appendChild(el("div", "zk-trace-sum", reasonLabel));
      });
      if (p.knowledge && typeof p.knowledge === "object" && p.knowledge.executed) {
        const kVal =
          p.knowledge.validation_status === "passed"
            ? "校验通过"
            : p.knowledge.validation_status === "failed"
              ? "校验未通过"
              : "未校验";
        box.appendChild(
          el(
            "div",
            "zk-trace-sum",
            `受控知识库：已执行 · ${provenanceAdoptionText(p.knowledge.used_in_final_answer)} · ${kVal}`,
          ),
        );
      }

      const plan = data.query_plan && typeof data.query_plan === "object" ? data.query_plan : null;
      if (plan) {
        const metricLabels = {
          actions: "今日要办",
          comparison: "期间与对象对比",
          comprehensive_health: "综合经营体检",
          conversation: "经营对话",
          custom_board: "自定义看板",
          data_completeness: "数据完整度",
          distill: "商圈与卖进洞察",
          expiry: "库存效期预警",
          fee: "期间费用",
          gross_margin: "毛利率",
          gross_profit: "毛利盈亏",
          growth_diagnosis: "四层增长诊断",
          inventory: "库存货值",
          knowledge: "受控行业知识",
          net_sales: "净销售额",
          returns: "退货",
          roi: "投入产出",
          sales_rep_performance: "业务员业绩",
          target_rebate: "目标与厂投进度",
          working_capital: "资金占用与账龄",
        };
        const entityLabels = {
          company: "全公司",
          store: "门店",
          customer: "客户",
          product: "商品",
          sales_rep: "业务员",
          region: "区域",
          mixed: "多类对象",
          unknown: "待澄清对象",
        };
        const metric = metricLabels[plan.metric] || "经营指标待核";
        const entity = entityLabels[plan.entity_dim] || "对象待核";
        const period = plan.period && typeof plan.period === "object" ? plan.period : {};
        const dateText = (value) => (/^\d{4}-\d{2}-\d{2}$/.test(String(value || "")) ? String(value) : "");
        const start = dateText(period.period_start);
        const end = dateText(period.period_end);
        const periodText = start && end ? ` · ${start} 至 ${end}` : "";
        box.appendChild(el("div", "zk-trace-sum", `查询计划：${metric} · ${entity}${periodText}`));
      }

      const groups = [
        ["ledger_fact", "已核事实"],
        ["knowledge_reference", "知识参考"],
        ["derived_scenario", "派生情景"],
        ["hypothesis", "待验证假设"],
        ["optional_action", "可选行动"],
      ];
      const claims = Array.isArray(p.claims) ? p.claims : [];
      const exemptionLabels = {
        brand_required: "品牌必配",
        key_account_required: "重点客户指定",
        category_completeness: "品类完整",
        new_sku_under_90_days: "新品上市时长",
        new_sku_age: "新品上市时长",
        no_substitute: "无替代品",
      };
      const exemptionStatusLabels = {
        verified: "已核",
        pending: "待核",
        not_applicable: "不适用",
        rejected: "未通过",
      };
      groups.forEach(([kind, label]) => {
        const items = claims.filter((claim) => claim && claim.content_class === kind);
        if (!items.length) return;
        const group = el("div", "zk-trace-item");
        group.appendChild(el("div", "zk-trace-step", label));
        items.forEach((claim) => {
          group.appendChild(el("div", "zk-trace-sum", claim.text || "内容待核"));
          appendProvenanceRefs(group, claim.evidence_refs);
          const preconditions = Array.isArray(claim.preconditions) ? claim.preconditions : [];
          if (preconditions.length) {
            group.appendChild(el("div", "zk-trace-args", `前置条件：${preconditions.join("；")}`));
          }
          const checks = claim.exemption_checks && typeof claim.exemption_checks === "object"
            ? claim.exemption_checks
            : {};
          Object.keys(checks).forEach((key) => {
            const check = checks[key] || {};
            const checkLabel = exemptionLabels[key] || "豁免核验";
            const statusLabel = exemptionStatusLabels[check.status] || "待核";
            group.appendChild(el("div", "zk-trace-args", `${checkLabel}：${statusLabel}`));
            appendProvenanceRefs(group, check.evidence_refs);
          });
        });
        box.appendChild(group);
      });

      const tools = Array.isArray(p.tools) ? p.tools : [];
      const cards = Array.isArray(p.knowledge_cards) ? p.knowledge_cards : [];
      if (tools.length || cards.length) {
        const sources = el("div", "zk-trace-item");
        sources.appendChild(el("div", "zk-trace-step", "工具/知识来源"));
        tools.forEach((tool) => {
          if (!tool || !tool.tool) return;
          const execution = tool.execution_status === "succeeded" ? "执行成功" : "执行失败";
          const adoption = provenanceAdoptionText(tool.used_in_final_answer);
          const source = provenanceSourceText(tool);
          const version = tool.knowledge_version ? ` · ${tool.knowledge_version}` : "";
          const reasonCode = tool.execution_status === "succeeded" ? tool.fallback_reason : tool.error_code;
          const reason = provenanceReasonText(reasonCode);
          const unusedReason =
            tool.used_in_final_answer !== true
              ? provenanceUnusedReasonText(tool.unused_reason, "工具")
              : "";
          const reasonText = [...new Set([reason, unusedReason].filter(Boolean))].join(" · ");
          sources.appendChild(
            el(
              "div",
              "zk-trace-sum",
              `${tool.tool} · ${execution} · ${adoption} · ${source}${version}${reasonText ? ` · ${reasonText}` : ""}`,
            ),
          );
          appendProvenanceRefs(sources, tool.evidence_refs);
        });
        const cardSourceLabels = {
          wx_original: "新经销原创授权",
          ar_card: "实战智囊卡",
          nc_licensed_ppt: "内参授权课件",
        };
        cards.forEach((card) => {
          if (!card || !card.card_id) return;
          const source = cardSourceLabels[card.source] || card.source || "来源待核";
          const version = card.knowledge_version || "版本待核";
          const unusedReason =
            card.used_in_final_answer !== true
              ? provenanceUnusedReasonText(card.unused_reason, "知识卡")
              : "";
          sources.appendChild(
            el(
              "div",
              "zk-trace-sum",
              `知识卡 ${card.card_id} · ${source} · ${version} · ${provenanceAdoptionText(card.used_in_final_answer)}${unusedReason ? ` · ${unusedReason}` : ""}`,
            ),
          );
          appendProvenanceRefs(sources, card.evidence_refs);
        });
        box.appendChild(sources);
      }

      const evPack = Array.isArray(p.evidence_pack) ? p.evidence_pack : [];
      if (evPack.length) {
        const kindLabels = {
          ledger_fact: "账本证据",
          company_rule: "公司红线",
          knowledge_card: "授权知识卡",
          expert_benchmark: "专家对标（非实绩）",
          derived_scenario: "派生测算",
        };
        const compLabels = {
          verified: "已核",
          partial: "部分待核",
          pending: "待核",
          unavailable: "不可用",
        };
        const statusLabels = {
          revoked: "已撤回",
          superseded: "已替代",
          archived: "已归档",
        };
        const packSec = el("div", "zk-trace-item zk-ev-pack");
        packSec.appendChild(el("div", "zk-trace-step", `确定性证据包（${evPack.length} 条）`));
        evPack.forEach((rec) => {
          if (!rec || !rec.evidence_id) return;
          const card = el("div", "zk-ev-card");
          const head = el("div", "zk-ev-head");
          head.appendChild(el("span", "zk-ev-id", rec.evidence_id));
          head.appendChild(el("span", "zk-ev-kind", kindLabels[rec.kind] || "证据"));
          const compTxt = compLabels[rec.completeness] || "";
          if (compTxt) {
            head.appendChild(
              el(
                "span",
                `zk-ev-badge${rec.completeness === "pending" || rec.completeness === "partial" ? " is-pending" : ""}`,
                compTxt,
              ),
            );
          }
          if (rec.status && rec.status !== "active" && statusLabels[rec.status]) {
            head.appendChild(el("span", "zk-ev-badge is-revoked", statusLabels[rec.status]));
          }
          if (rec.citation_restricted) {
            head.appendChild(el("span", "zk-ev-badge is-restricted", "仅内部参考 · 勿外传"));
          }
          card.appendChild(head);
          if (rec.summary) {
            card.appendChild(el("div", "zk-trace-sum", rec.summary));
          }
          const metaParts = [
            rec.source_tool ? `工具：${rec.source_tool}` : "",
            rec.period ? `期间：${rec.period}` : "",
            rec.version ? `版本：${rec.version}` : "",
            Array.isArray(rec.lineage) && rec.lineage.length
              ? `血缘：${rec.lineage.join(" + ")}`
              : "",
            rec.source_ref ? `来源：${rec.source_ref}` : "",
          ].filter(Boolean);
          if (metaParts.length) {
            card.appendChild(el("div", "zk-trace-args", metaParts.join(" · ")));
          }
          if (rec.pending_reason) {
            card.appendChild(el("div", "zk-trace-args", `待核说明：${rec.pending_reason}`));
          }
          const kvs = Array.isArray(rec.key_values) ? rec.key_values : [];
          if (kvs.length) {
            const kvRow = el("div", "zk-ev-kvs");
            kvs.slice(0, 8).forEach((kv) => {
              if (!kv) return;
              const valTxt =
                kv.completeness !== "verified" || kv.value === null || kv.value === undefined
                  ? `待核${kv.pending_reason ? `（${kv.pending_reason}）` : ""}`
                  : Array.isArray(kv.display_forms) && kv.display_forms.length
                    ? kv.display_forms[0]
                    : String(kv.value);
              kvRow.appendChild(
                el(
                  "span",
                  `zk-ev-kv${kv.completeness !== "verified" ? " is-pending" : ""}`,
                  `${kv.metric_label || kv.metric_key}：${valTxt}`,
                ),
              );
            });
            card.appendChild(kvRow);
          }
          packSec.appendChild(card);
        });
        box.appendChild(packSec);
      }

      hostNode.appendChild(box);
    }

    function appendNumericHighlightedLine(targetNode, lineText, lineStart, spans) {
      const text = String(lineText || "");
      const validSpans = (Array.isArray(spans) ? spans : [])
        .filter(
          (sp) =>
            sp &&
            typeof sp.start === "number" &&
            typeof sp.end === "number" &&
            sp.end > sp.start &&
            sp.start >= lineStart &&
            sp.end <= lineStart + text.length,
        )
        .sort((a, b) => a.start - b.start);
      if (!validSpans.length) {
        targetNode.textContent = keepNegTogether(text);
        return;
      }
      const clsMap = {
        verified: "is-verified",
        value_only_match: "is-value-only",
        unbound_value: "is-unbound",
        masked: "is-masked",
        knowledge_ref: "is-ref",
        expert_ref: "is-ref",
        rule_ref: "is-ref",
      };
      const makeTextNode = (txt) =>
        typeof document.createTextNode === "function"
          ? document.createTextNode(txt)
          : el("span", "", txt);
      let cursor = 0;
      validSpans.forEach((sp) => {
        const rs = sp.start - lineStart;
        const re = sp.end - lineStart;
        if (rs < cursor) return;
        const sliceText = text.slice(rs, re);
        if (sp.text && sliceText !== sp.text) return;
        if (rs > cursor) {
          targetNode.appendChild(makeTextNode(keepNegTogether(text.slice(cursor, rs))));
        }
        const spEl = el(
          "span",
          `zk-num-span ${clsMap[sp.status] || "is-unbound"}`,
          sliceText,
        );
        const tip = [sp.evidence_id ? `[${sp.evidence_id}]` : "", sp.note || ""]
          .filter(Boolean)
          .join(" ");
        if (tip) spEl.title = tip;
        targetNode.appendChild(spEl);
        cursor = re;
      });
      if (cursor < text.length) {
        targetNode.appendChild(makeTextNode(keepNegTogether(text.slice(cursor))));
      }
    }

    function renderBotBubbleContents(bubble, data, cardOrigin, row) {
      bubble.replaceChildren();

      // WO-61：DeepSeek Agent Harness 纯净自然对话气泡（彻底剔除旧版 6 宫格报表老卡与固定跳转按钮）
      if (data && data.engine_mode === "byok_harness") {
        bubble.classList.add("is-conv-bubble");
        const localHost = el("div", "zk-card-local zk-bubble-conv");
        const provenance =
          data.answer_provenance && typeof data.answer_provenance === "object"
            ? data.answer_provenance
            : null;
        const meta = el("div", "zk-b-meta");
        meta.appendChild(el("span", "zk-b-name", "啄客AI 参谋"));
        const engBadgeNode = el("span", "zk-b-eng zk-eng-byok", harnessProvenanceBadge(data));
        meta.appendChild(engBadgeNode);
        const rawTrace = Array.isArray(data.tool_trace) ? data.tool_trace : [];
        const usedExpertMcp = Boolean(
          !provenance &&
            ((data.intent_label && String(data.intent_label).indexOf("专家会员") >= 0) ||
              rawTrace.some(
                (t) => t && String(t.tool || "").indexOf("expert_mcp_") === 0 && t.ok !== false,
              )),
        );
        if (usedExpertMcp) {
          meta.appendChild(el("span", "zk-b-mcp-pill", "新经销专家会员 MCP"));
        }
        const tsConv = nowTimeLabel();
        if (tsConv) meta.appendChild(el("span", "zk-b-time", tsConv));
        localHost.appendChild(meta);
        if (provenance) appendExpertProvenanceStatus(localHost, provenance);

        const convBody = el("div", "zk-conv-body");
        const replyStr = String(data.reply || "");
        const numericSpans =
          provenance && Array.isArray(provenance.numeric_spans) ? provenance.numeric_spans : [];
        const lineRanges = [];
        let scanPos = 0;
        while (scanPos < replyStr.length) {
          const nlIdx = replyStr.indexOf("\n", scanPos);
          const endPos = nlIdx < 0 ? replyStr.length : nlIdx;
          const rawPiece = replyStr.slice(scanPos, endPos);
          const trimmed = rawPiece.trim();
          if (trimmed) {
            const leadWs = rawPiece.indexOf(trimmed);
            lineRanges.push({ raw: trimmed, start: scanPos + (leadWs >= 0 ? leadWs : 0) });
          }
          if (nlIdx < 0) break;
          scanPos = nlIdx + 1;
        }
        let activeUl = null;
        if (lineRanges.length) {
          lineRanges.forEach(({ raw: rawLn, start: lnStart }) => {
            const isBulletLn = /^(?:[*•]\s+|-(?!\s*[\d¥￥])\s+)/.test(rawLn);
            const cleaned = cleanPlainLine(rawLn);
            if (!cleaned) return;
            const useSpans = numericSpans.length && cleaned === rawLn;
            if (isBulletLn) {
              if (!activeUl) {
                activeUl = el("ul", "zk-b-list zk-conv-list");
                convBody.appendChild(activeUl);
              }
              const li = el("li", "");
              if (useSpans) {
                appendNumericHighlightedLine(li, cleaned, lnStart, numericSpans);
              } else {
                li.textContent = keepNegTogether(cleaned);
              }
              activeUl.appendChild(li);
            } else {
              activeUl = null;
              const pNode = el("p", "zk-b-text zk-conv-p");
              if (useSpans) {
                appendNumericHighlightedLine(pNode, cleaned, lnStart, numericSpans);
              } else {
                pNode.textContent = keepNegTogether(cleaned);
              }
              convBody.appendChild(pNode);
            }
          });
        } else {
          convBody.appendChild(el("p", "zk-b-text zk-conv-p", "已完成回复。"));
        }
        const convBullets = Array.isArray(data.bullets) ? data.bullets : [];
        if (convBullets.length) {
          const ul = activeUl || el("ul", "zk-b-list zk-conv-list");
          convBullets.forEach((bTxt) => {
            const cleanB = cleanPlainLine(bTxt);
            if (cleanB) ul.appendChild(el("li", "", keepNegTogether(cleanB)));
          });
          if (!activeUl && ul.children.length) convBody.appendChild(ul);
        }
        localHost.appendChild(convBody);

        const advisoryNotes =
          provenance && Array.isArray(provenance.advisory_notes) ? provenance.advisory_notes : [];
        if (advisoryNotes.length) {
          const advBox = el("div", "zk-advisory-box");
          advisoryNotes.forEach((note) => {
            if (!note || !note.message) return;
            const rowEl = el(
              "div",
              `zk-advisory-item${note.severity === "warning" ? " is-warn" : " is-info"}`,
            );
            rowEl.appendChild(
              el(
                "span",
                "zk-advisory-tag",
                note.severity === "warning" ? "核查提示" : "参考清单",
              ),
            );
            rowEl.appendChild(el("span", "zk-advisory-msg", keepNegTogether(note.message)));
            advBox.appendChild(rowEl);
          });
          if (advBox.children.length) localHost.appendChild(advBox);
        }

        const redlineNotices =
          provenance && Array.isArray(provenance.applicable_redlines)
            ? provenance.applicable_redlines
            : [];
        if (redlineNotices.length) {
          const redBox = el("div", "zk-kb-box zk-redline-box");
          redlineNotices.forEach((rn) => {
            if (!rn || !rn.title) return;
            const itemEl = el("div", "zk-kb-item is-conflict");
            const itemTop = el("div", "zk-kb-item-top");
            const badgeTxt = `${rn.evidence_id || "R"} · ${rn.authority_level === "safety_floor" ? "资金安全带" : "公司红线提醒"}`;
            itemTop.appendChild(el("span", "zk-kb-badge is-conflict", badgeTxt));
            const titleTxt = rn.rule_version ? `${rn.title}（v${rn.rule_version}）` : rn.title;
            itemTop.appendChild(el("span", "zk-kb-item-title", titleTxt));
            itemEl.appendChild(itemTop);
            if (rn.summary) {
              itemEl.appendChild(el("div", "zk-kb-item-sum", keepNegTogether(rn.summary)));
            }
            if (rn.stripped_actions_count > 0) {
              itemEl.appendChild(
                el(
                  "div",
                  "zk-trace-args",
                  `已按公司红线自动移除 ${rn.stripped_actions_count} 项冲突可执行动作`,
                ),
              );
            }
            redBox.appendChild(itemEl);
          });
          if (redBox.children.length) localHost.appendChild(redBox);
        }

        const docRefs = Array.isArray(data.doc_refs) ? data.doc_refs : [];
        if (docRefs.length) {
          const docBox = el("div", "zk-doc-box");
          docBox.appendChild(el("span", "zk-doc-lbl", "相关原单："));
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

        const linkActions = (Array.isArray(data.actions) ? data.actions : []).filter(
          (act) => act && act.kind === "link",
        );
        if (linkActions.length) {
          const actRow = el("div", "zk-act-row");
          linkActions.forEach((act) => {
            const btn = el("button", "zk-act-btn", act.label || "打开");
            btn.type = "button";
            btn.addEventListener("click", () => triggerAction(act, cardOrigin));
            actRow.appendChild(btn);
          });
          localHost.appendChild(actRow);
        }

        const conflictRules = (
          Array.isArray(data.judgment_context) ? data.judgment_context : []
        ).filter((it) => it && it.conflict_flag);
        if (conflictRules.length) {
          const kbBox = el("div", "zk-kb-box");
          conflictRules.forEach((it) => {
            const itemEl = el("div", "zk-kb-item is-conflict");
            const itemTop = el("div", "zk-kb-item-top");
            itemTop.appendChild(el("span", "zk-kb-badge is-conflict", "触碰公司红线"));
            itemTop.appendChild(el("span", "zk-kb-item-title", it.title || ""));
            itemEl.appendChild(itemTop);
            if (it.summary) {
              itemEl.appendChild(el("div", "zk-kb-item-sum", keepNegTogether(it.summary)));
            }
            kbBox.appendChild(itemEl);
          });
          localHost.appendChild(kbBox);
        }

        if (provenance) appendProvenanceDetails(localHost, data);
        appendTraceDetails(localHost, rawTrace);
        if (data.disclosure) {
          localHost.appendChild(el("div", "zk-b-disc zk-conv-disc", data.disclosure));
        }

        const cloudSlot = el("div", "zk-card-cloud-slot hidden");
        bubble.appendChild(localHost);
        bubble.appendChild(cloudSlot);
        if (row) {
          row._zkBubble = bubble;
          row._zkLocalHost = localHost;
          row._zkCloudSlot = cloudSlot;
          row._zkEngBadge = engBadgeNode;
          row._zkCardOrigin = cardOrigin || null;
        }
        return;
      }

      bubble.classList.remove("is-conv-bubble");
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

      // WO-60 Harness：本轮工具调用轨迹折叠展示（100% 纯 DOM，零 innerHTML）
      appendTraceDetails(localHost, data.tool_trace);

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

      // WO-61：纯净「自配大模型免费对话查账 + 新经销专家会员 MCP（订阅制）」顶栏，彻底移除积分与 5 档切换
      if (isMembershipMcpMode(cloudStatus)) {
        cloudBarEl.classList.remove("hidden");
        selectedChannel = cloudStatus.byok_enabled && eligible ? "byok" : "local";
        const mem = cloudStatus.expert_membership || {};
        const bar = el("div", "zk-cloud-active-bar zk-mcp-status-bar");
        const leftGroup = el("div", "zk-mcp-bar-group");

        const modelReady = Boolean(cloudStatus.byok_enabled);
        const modelText = modelReady
          ? `${cloudStatus.byok_model || "自有大模型"} 对话已就绪`
          : "未连接大模型 · 点击配置";
        const modelBtn = el(
          "button",
          `zk-cloud-bal${modelReady ? "" : " is-low"}`,
          modelText,
        );
        modelBtn.type = "button";
        modelBtn.title = canManage
          ? "点击配置自有大模型密钥与工具查账开关（查本机账本永久免费）"
          : "当前企业大模型连接状态";
        if (canManage) {
          modelBtn.addEventListener("click", () => openCloudModal("byok"));
        } else {
          modelBtn.disabled = true;
        }
        leftGroup.appendChild(modelBtn);

        if (cloudStatus.byok_harness_enabled) {
          leftGroup.appendChild(buildHarnessTag());
        }

        let memLabel = "开通新经销专家会员 MCP";
        let memCls = "zk-mcp-sub-btn";
        if (mem.status === "active" && mem.mcp_mounted) {
          memLabel = mem.expires_date
            ? `专家会员 MCP 已挂载 · 至 ${mem.expires_date}`
            : "专家会员 MCP 已挂载";
          memCls = "zk-mcp-sub-btn is-active";
        } else if (mem.status === "active" && !mem.enabled) {
          memLabel = "专家会员 MCP 已暂停";
          memCls = "zk-mcp-sub-btn is-paused";
        } else if (mem.status === "expired") {
          memLabel = "专家会员已到期 · 续订";
          memCls = "zk-mcp-sub-btn is-expired";
        }
        const memBtn = el("button", memCls, memLabel);
        memBtn.id = "zk-mcp-membership-btn";
        memBtn.type = "button";
        memBtn.title = "查看新经销专家订阅会员状态、有效期与已挂载的专家 MCP 工具集";
        memBtn.addEventListener("click", () => openCloudModal("membership"));
        leftGroup.appendChild(memBtn);
        bar.appendChild(leftGroup);

        if (canManage) {
          const setBtn = el("button", "zk-cloud-btn", "设置");
          setBtn.id = "zk-advisor-settings-btn";
          setBtn.type = "button";
          setBtn.addEventListener("click", () =>
            openCloudModal(cloudStatus.byok_enabled ? "membership" : "byok"),
          );
          bar.appendChild(setBtn);
        }
        cloudBarEl.appendChild(bar);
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
          if (cloudStatus.byok_harness_enabled) {
            bar.appendChild(buildHarnessTag());
          }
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
      if (cloudStatus.byok_harness_enabled) {
        bar.appendChild(buildHarnessTag());
      }
      cloudBarEl.appendChild(bar);
    }

    function buildHarnessTag() {
      const tag = el("span", "zk-cloud-harness-tag", "工具查账已启用");
      tag.title =
        "已开启智能工具查账：自有模型可多步调用本机只读工具，明文查账结果仅直发您自配的模型接口";
      return tag;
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
          if (reqStartClock > lastDebitDoneClock) {
            authoritativeWalletBalance = nextStatus.wallet.balance_credits;
            lastStatusDoneClock = ++walletClock;
          } else if (authoritativeWalletBalance !== null) {
            nextStatus.wallet.balance_credits = authoritativeWalletBalance;
          }
        }
        cloudStatus = nextStatus;
        renderCloudBar();
        if (
          msgListEl &&
          msgListEl.children.length === 1 &&
          msgListEl.firstChild &&
          msgListEl.firstChild.classList.contains("zk-msg-welcome")
        ) {
          renderWelcomeDom();
        }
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
      const useMembershipMcpModal = isMembershipMcpMode(initStatus);
      let activeTab = useMembershipMcpModal
        ? initialTab === "membership" || initialTab === "cloud"
          ? "membership"
          : "byok"
        : initialTab === "byok"
          ? "byok"
          : "cloud";

      const overlay = el("div", "zk-cmodal-overlay");
      overlay.id = "zk-cloud-modal";
      const box = el("div", "zk-cmodal-box");

      const mHead = el("div", "zk-cmodal-head");
      mHead.appendChild(
        el(
          "h4",
          "zk-cmodal-title",
          useMembershipMcpModal
            ? "啄客AI 大模型连接与专家会员 MCP 设置"
            : "啄客AI 专家智囊团与大模型设置",
        ),
      );
      const mClose = el("button", "zk-head-x", "×");
      mClose.type = "button";
      mClose.addEventListener("click", closeCloudModal);
      mHead.appendChild(mClose);
      box.appendChild(mHead);

      const tabs = el("div", "zk-cmodal-tabs");
      const tabCloud = el(
        "button",
        "zk-cmodal-tab",
        useMembershipMcpModal
          ? "专家会员 MCP（订阅制）"
          : initStatus.activated
            ? "积分充值与授权"
            : "领码激活（送2000分）",
      );
      tabCloud.type = "button";
      const tabByok = el(
        "button",
        "zk-cmodal-tab",
        useMembershipMcpModal ? "大模型连接（免费查账）" : "接入自有大模型",
      );
      tabByok.type = "button";
      if (useMembershipMcpModal) {
        tabs.appendChild(tabByok);
        tabs.appendChild(tabCloud);
      } else {
        tabs.appendChild(tabCloud);
        tabs.appendChild(tabByok);
      }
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
        const mcpMode = isMembershipMcpMode(status);
        const canManage =
          status.can_manage !== undefined
            ? Boolean(status.can_manage)
            : status.eligible_for_cloud === undefined;
        if (mcpMode) {
          tabByok.textContent = "大模型连接（免费查账）";
          tabCloud.textContent = "专家会员 MCP（订阅制）";
          tabByok.classList.toggle("is-active", activeTab === "byok");
          tabCloud.classList.toggle("is-active", activeTab === "membership");
        } else {
          tabCloud.textContent = status.activated ? "积分充值与授权" : "领码激活（送2000分）";
          tabCloud.classList.toggle("is-active", activeTab === "cloud");
          tabByok.classList.toggle("is-active", activeTab === "byok");
        }
        feedbackEl.classList.add("hidden");
        bodyHost.replaceChildren();

        if (mcpMode && activeTab === "membership") {
          const mem = status.expert_membership || {};
          const memCard = el(
            "div",
            `zk-mcp-card${mem.status === "active" ? " is-active" : mem.status === "expired" ? " is-expired" : ""}`,
          );
          let badgeTxt = "未开通订阅";
          if (mem.status === "active" && mem.mcp_mounted) badgeTxt = "订阅生效中 · MCP 已挂载";
          else if (mem.status === "active") badgeTxt = "订阅有效 · 已暂停挂载";
          else if (mem.status === "expired") badgeTxt = "订阅已到期";
          const headLine = el("div", "zk-mcp-card-head");
          headLine.appendChild(
            el("strong", "zk-mcp-card-plan", mem.plan_label || "新经销快消专家智囊订阅会员"),
          );
          headLine.appendChild(el("span", "zk-mcp-card-badge", badgeTxt));
          memCard.appendChild(headLine);

          if (mem.status === "active" || mem.status === "expired") {
            const daysInfo =
              mem.status === "active" && typeof mem.days_remaining === "number"
                ? `（剩余 ${mem.days_remaining} 天 · 有效期内不限次调用）`
                : "";
            memCard.appendChild(
              el(
                "div",
                "zk-mcp-card-exp",
                `订阅有效期至：${mem.expires_date || "--"}${daysInfo}`,
              ),
            );
          } else {
            memCard.appendChild(
              el(
                "div",
                "zk-mcp-card-exp",
                "本机 21 个账本查账工具永久免费；开通专家会员后，对话自动挂载新经销远端专家 MCP 工具集，按期订阅、不限次调用、无单次扣分。",
              ),
            );
          }
          memCard.appendChild(
            el(
              "div",
              "zk-mcp-card-priv",
              "隐私边界：专家 MCP 仅接收脱敏后的销退率、毛利率等比例特征与业态枚举，绝不外发客户名、手机号或原始单据。",
            ),
          );
          bodyHost.appendChild(memCard);

          const tools = Array.isArray(mem.tools) ? mem.tools : [];
          if (tools.length) {
            const tList = el("div", "zk-mcp-tool-list");
            tools.forEach((toolItem) => {
              const rowEl = el("div", "zk-mcp-tool-item");
              const rowTop = el("div", "zk-mcp-tool-top");
              rowTop.appendChild(el("span", "zk-mcp-tool-name", toolItem.label || toolItem.name));
              rowTop.appendChild(
                el(
                  "span",
                  `zk-mcp-tool-st${mem.mcp_mounted ? " is-on" : ""}`,
                  mem.mcp_mounted ? "已挂载" : "待挂载",
                ),
              );
              rowEl.appendChild(rowTop);
              if (toolItem.description) {
                rowEl.appendChild(el("div", "zk-mcp-tool-desc", toolItem.description));
              }
              tList.appendChild(rowEl);
            });
            bodyHost.appendChild(tList);
          }

          if (!canManage) {
            bodyHost.appendChild(
              el("p", "zk-cmodal-p", "仅公司老板或系统管理员可激活、续期或开关新经销专家会员 MCP。"),
            );
            return;
          }

          if (mem.status === "active") {
            const mountLbl = el("label", "zk-cmodal-check");
            const mountCb = document.createElement("input");
            mountCb.type = "checkbox";
            mountCb.checked = Boolean(mem.enabled);
            mountLbl.appendChild(mountCb);
            mountLbl.appendChild(
              el("span", "", "在 AI 参谋对话中自动挂载新经销专家会员 MCP 工具集"),
            );
            mountCb.addEventListener("change", async () => {
              if (!api || !isModalIdentityValid()) {
                mountCb.checked = !mountCb.checked;
                closeCloudModal();
                return;
              }
              const nextEnabled = Boolean(mountCb.checked);
              mountCb.disabled = true;
              try {
                await api.post("/api/workbench/advisor/membership/toggle", {
                  enabled: nextEnabled,
                });
                await refreshCloudStatus();
                if (!isModalIdentityValid()) return;
                renderBody();
                showFeedback(
                  nextEnabled ? "已挂载新经销专家会员 MCP 工具集" : "已暂停挂载专家会员 MCP 工具集",
                  false,
                );
              } catch (e) {
                mountCb.checked = !nextEnabled;
                showFeedback(e && e.message ? e.message : "切换失败", true);
              } finally {
                mountCb.disabled = false;
              }
            });
            bodyHost.appendChild(mountLbl);
          }

          if (mem.status !== "active" && promo.wechat_qr_data_uri) {
            const qrWrap = el("div", "zk-cmodal-qr");
            const qrImg = document.createElement("img");
            qrImg.src = promo.wechat_qr_data_uri;
            qrImg.alt = "新经销官方顾问微信二维码";
            qrImg.width = 136;
            qrImg.height = 136;
            qrWrap.appendChild(qrImg);
            qrWrap.appendChild(
              el(
                "div",
                "zk-cmodal-qr-lbl",
                `${promo.wechat_display_name || "新经销官方顾问"} · 微信联系获取专家会员订阅码`,
              ),
            );
            bodyHost.appendChild(qrWrap);
          }

          const subBox = el("div", "zk-cmodal-subbox");
          subBox.appendChild(
            el(
              "div",
              "zk-mcp-sub-title",
              mem.status === "active" ? "续期或更新会员订阅码" : "输入会员订阅码开通专家 MCP",
            ),
          );
          const subCodeInp = document.createElement("input");
          subCodeInp.id = "zk-mcp-sub-code-input";
          subCodeInp.className = "zk-fb-input";
          subCodeInp.type = "text";
          subCodeInp.placeholder = "请输入新经销专家会员订阅码";
          subBox.appendChild(subCodeInp);

          const subUrlInp = document.createElement("input");
          subUrlInp.className = "zk-fb-input";
          subUrlInp.type = "url";
          subUrlInp.value = mem.mcp_base_url || status.cloud_base_url || "";
          subUrlInp.placeholder = "远端专家 MCP 服务地址（https://...，官方签名订阅码可留空）";
          if (!subUrlInp.value) {
            subBox.appendChild(subUrlInp);
          }

          const subConsentLbl = el("label", "zk-cmodal-check");
          const subConsentCb = document.createElement("input");
          subConsentCb.id = "zk-mcp-sub-consent-cb";
          subConsentCb.type = "checkbox";
          subConsentCb.checked = Boolean(mem.consent_accepted);
          subConsentLbl.appendChild(subConsentCb);
          subConsentLbl.appendChild(
            el(
              "span",
              "",
              "我已知晓并同意：调用专家会员 MCP 时仅发送脱敏后的经营比率与业态枚举，不上传任何客户实名与原始单据。",
            ),
          );
          subBox.appendChild(subConsentLbl);

          const subActBtn = el(
            "button",
            "zk-cloud-cta-btn is-primary",
            mem.status === "active" ? "确认续期订阅" : "激活专家会员并挂载 MCP",
          );
          subActBtn.id = "zk-mcp-sub-activate-btn";
          subActBtn.type = "button";
          subActBtn.addEventListener("click", async () => {
            if (!api || !isModalIdentityValid()) {
              closeCloudModal();
              return;
            }
            subActBtn.disabled = true;
            try {
              const res = await api.post("/api/workbench/advisor/membership/activate", {
                subscription_code: subCodeInp.value.trim(),
                mcp_base_url: subUrlInp.value.trim(),
                consent_accepted: Boolean(subConsentCb.checked),
              });
              await refreshCloudStatus();
              if (!isModalIdentityValid()) return;
              renderBody();
              showFeedback(
                `专家会员已生效（有效期至 ${res.expires_date || "--"}），专家 MCP 工具集已自动挂载！`,
                false,
              );
            } catch (e) {
              showFeedback(e && e.message ? e.message : "订阅码验证失败", true);
            } finally {
              subActBtn.disabled = false;
            }
          });
          subBox.appendChild(subActBtn);
          bodyHost.appendChild(subBox);
          return;
        }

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
              mcpMode
                ? "接入 DeepSeek 或本机 Ollama 后可进行多轮对话。启用智能工具查账需另行授权。专家会员还可使用新经销专家 MCP 工具集。"
                : "接入您自己的大模型不消耗专家额度，可用于分析您自己的账本趋势，不包含新经销行业知识库、专家智囊库与闭源诊断技能。",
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
          const initialProvKey = Object.keys(providers);
          const initialProv =
            status.byok_provider &&
            Object.prototype.hasOwnProperty.call(providers, status.byok_provider)
              ? status.byok_provider
              : initialProvKey[0] || "";
          if (initialProv) provSel.value = initialProv;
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
          bModel.placeholder = "模型名称（如 deepseek-flash / qwen-plus）";
          bodyHost.appendChild(bModel);

          const bKey = document.createElement("input");
          bKey.className = "zk-fb-input";
          bKey.type = "password";
          bKey.placeholder = status.byok_has_api_key ? "已保存密钥（留空保持不变）" : "输入您的 API Key（仅加密落盘本机 0600 文件）";
          bodyHost.appendChild(bKey);
          bodyHost.appendChild(
            el(
              "p",
              "zk-cmodal-p",
              "测试连接会发送一次测试请求。云端接口按供应商规则计费。DeepSeek 旧模型名可改为 deepseek-flash。整批订单分析请在「数据健康」中另选 Flash 或 Pro，逐批确认费用。",
            ),
          );

          const ollLbl = el("label", "zk-cmodal-check");
          const ollCb = document.createElement("input");
          ollCb.type = "checkbox";
          ollCb.checked = Boolean(status.byok_allow_local_ollama);
          ollLbl.appendChild(ollCb);
          ollLbl.appendChild(el("span", "", "显式授权连接本机 Ollama（127.0.0.1:11434）"));
          bodyHost.appendChild(ollLbl);

          // WO-60 智能工具查账（Harness）：默认关闭，开启必须同时勾选明文查账结果外发知情同意
          const harnessBox = el("div", "zk-cmodal-subbox zk-harness-box");
          const harnessLbl = el("label", "zk-cmodal-check zk-harness-check");
          const harnessCb = document.createElement("input");
          harnessCb.type = "checkbox";
          harnessCb.checked = Boolean(status.byok_harness_enabled);
          harnessLbl.appendChild(harnessCb);
          harnessLbl.appendChild(
            el("span", "", "启用智能工具查账（DeepSeek Harness，支持自由口语与多步查账）"),
          );
          harnessBox.appendChild(harnessLbl);

          const harnessConsentLbl = el("label", "zk-cmodal-check zk-harness-consent");
          const harnessConsentCb = document.createElement("input");
          harnessConsentCb.type = "checkbox";
          harnessConsentCb.checked = Boolean(status.byok_harness_consent_at);
          harnessConsentLbl.appendChild(harnessConsentCb);
          harnessConsentLbl.appendChild(
            el(
              "span",
              "",
              "我已知悉并同意：启用后，本机查账工具返回的结构化明细（含商品、客户名称与金额）及本视角对话上下文将直发到我自配的模型接口，用于生成回答，不再剥离名称和金额；平台不留存这些数据。未勾选则无法启用。",
            ),
          );
          harnessBox.appendChild(harnessConsentLbl);

          const harnessHint = el(
            "div",
            "zk-cmodal-hint zk-harness-hint hidden",
            "当前供应商暂不支持工具调用，请选择 DeepSeek、OpenAI 兼容接口或本机 Ollama 后再启用智能工具查账。",
          );
          harnessBox.appendChild(harnessHint);
          bodyHost.appendChild(harnessBox);

          const syncHarnessAvailability = () => {
            const supported = HARNESS_SUPPORTED_PROVIDERS.indexOf(provSel.value) !== -1;
            harnessCb.disabled = !supported;
            if (supported) {
              harnessHint.classList.add("hidden");
            } else {
              harnessHint.classList.remove("hidden");
            }
          };
          syncHarnessAvailability();
          // 知情同意必须由本人显式勾选：勾选启用但未勾同意时只提示，绝不代为勾选
          harnessCb.addEventListener("change", () => {
            if (harnessCb.checked && !harnessConsentCb.checked) {
              showFeedback("启用智能工具查账前必须先勾选明文查账结果外发知情同意", true);
            }
          });

          provSel.addEventListener("change", () => {
            const p = providers[provSel.value];
            if (p) {
              bUrl.value = p.base_url || "";
              bModel.value = p.default_model || "";
              ollCb.checked = provSel.value === "ollama_local";
            }
            syncHarnessAvailability();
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
            if (
              harnessCb.checked &&
              !harnessCb.disabled &&
              !harnessConsentCb.checked
            ) {
              showFeedback("启用智能工具查账前必须先勾选明文查账结果外发知情同意", true);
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
                harness_enabled: Boolean(harnessCb.checked && !harnessCb.disabled),
                harness_plaintext_consent: Boolean(harnessConsentCb.checked),
              });
              selectedChannel = "byok";
              await refreshCloudStatus();
              renderBody();
              const harnessTurnedOn = Boolean(
                harnessCb.checked && !harnessCb.disabled && harnessConsentCb.checked,
              );
              showFeedback(
                harnessTurnedOn
                  ? "自有大模型已保存并启用（不消耗专家额度），智能工具查账已开启"
                  : "自有大模型已保存并启用（不消耗专家额度）",
                false,
              );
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
        activeTab = isMembershipMcpMode(cloudStatus) ? "membership" : "cloud";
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
      const fee =
        typeof poll.credits_charged === "number"
          ? poll.credits_charged
          : poll.response && typeof poll.response.cloud_credits_charged === "number"
            ? poll.response.cloud_credits_charged
            : null;
      if (typeof poll.balance_credits === "number") {
        if (typeof fee === "number" && fee > 0) {
          const submitClk =
            effOrigin && !effOrigin.isRecovered ? Number(effOrigin.walletSubmitClock || 0) : 0;
          if (authoritativeWalletBalance === null || submitClk > lastDebitDoneClock) {
            authoritativeWalletBalance = poll.balance_credits;
          } else {
            authoritativeWalletBalance = Math.min(authoritativeWalletBalance, poll.balance_credits);
          }
          lastDebitDoneClock = ++walletClock;
        } else if (authoritativeWalletBalance === null) {
          authoritativeWalletBalance = poll.balance_credits;
        }
        if (cloudStatus && cloudStatus.wallet && authoritativeWalletBalance !== null) {
          cloudStatus.wallet.balance_credits = authoritativeWalletBalance;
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
        const effJid = cardOrigin && cardOrigin.cloudJobId ? String(cardOrigin.cloudJobId) : "";
        if (effJid && jobCardsByJobId.has(effJid)) {
          const reg = jobCardsByJobId.get(effJid);
          if (reg && !reg.settled) {
            reg.polling = false;
          }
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
      const cursorKey = typeof cursorOpt === "string" ? cursorOpt.trim() : "";
      const inflightKey = `${myEpoch}:${expectedLens}:${cursorKey}`;
      if (inflightRecoveryByCursor.has(inflightKey)) {
        return inflightRecoveryByCursor.get(inflightKey);
      }
      const cursorParam = cursorKey ? `?cursor=${encodeURIComponent(cursorKey)}` : "";
      const runPromise = (async () => {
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
            const itemRole =
              (item.response && item.response.role) ||
              (item.local_draft && item.local_draft.role) ||
              "";
            if (itemRole && String(itemRole) !== expectedLens) {
              return;
            }
            if (jobCardsByJobId.has(jid)) {
              const existing = jobCardsByJobId.get(jid);
              recoveredJobIds.add(jid);
              if (
                existing &&
                !existing.settled &&
                existing.row &&
                existing.row.parentNode === msgListEl
              ) {
                if ((item.status === "ready" || item.status === "failed") && item.response) {
                  if (item.status === "ready") {
                    applyCompletedJobPayloadToCard(
                      existing.row,
                      {
                        status: "ready",
                        response: item.response,
                        credits_charged:
                          typeof item.response.cloud_credits_charged === "number"
                            ? item.response.cloud_credits_charged
                            : null,
                        balance_credits:
                          typeof item.response.cloud_balance_credits === "number"
                            ? item.response.cloud_balance_credits
                            : null,
                      },
                      existing.origin,
                    );
                  } else {
                    existing.settled = true;
                    existing.polling = false;
                    renderBotBubbleContents(
                      existing.row._zkBubble,
                      item.response,
                      existing.origin,
                      existing.row,
                    );
                  }
                } else if (item.status === "running" && item.recovery_token && !existing.polling) {
                  existing.polling = true;
                  pollCloudAdvisorResult(item.recovery_token, existing.row, 800, existing.origin);
                }
              }
              return;
            }
            if (recoveredJobIds.has(jid)) {
              return;
            }
            recoveredJobIds.add(jid);
            const curFilters =
              ctx && typeof ctx.getFilters === "function" ? { ...(ctx.getFilters() || {}) } : {};
            const baseCeiling =
              (item.orig_filters && typeof item.orig_filters === "object" && item.orig_filters) ||
              rememberedJobOrigFilters.get(jid) ||
              curFilters;
            const recFilters = sanitizeCeilingFilters(baseCeiling);
            const validCreatedTs =
              typeof item.created_at_ts === "number" &&
              Number.isFinite(item.created_at_ts) &&
              item.created_at_ts > 0
                ? item.created_at_ts
                : 0;
            const recOpts = {
              updateLatestManual: false,
              isRecovered: true,
              cloudJobId: jid,
              turnTsOverride: validCreatedTs,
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
          /* 恢复或加载更多失败时恢复按钮可点击态，允许网络恢复后原地重试 */
          if (!isLoggingOut && myEpoch === sessionEpoch) {
            renderRecoverMoreButton();
          }
        } finally {
          inflightRecoveryByCursor.delete(inflightKey);
        }
      })();
      inflightRecoveryByCursor.set(inflightKey, runPromise);
      return runPromise;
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
      const isRecovered = Boolean(opts && opts.isRecovered);
      const turnTs = isRecovered
        ? opts &&
          typeof opts.turnTsOverride === "number" &&
          Number.isFinite(opts.turnTsOverride) &&
          opts.turnTsOverride > 0
          ? opts.turnTsOverride
          : 0
        : opts && typeof opts.turnTsOverride === "number" && opts.turnTsOverride > 0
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
        (qsObj && qsObj.forbid_paid) ||
          (res && res.forbid_paid) ||
          (payload && payload.forbid_paid) ||
          textDir.forbidPaid,
      );
      const forbidPolish = Boolean(
        forbidRemote ||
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
      const cleanOrigFilters = sanitizeCeilingFilters(ceilingFilters);
      if (!isRecovered && cloudJobId && Object.keys(cleanOrigFilters).length > 0) {
        rememberedJobOrigFilters.set(cloudJobId, clonePlainObject(cleanOrigFilters));
      }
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

    // ── WO-60 智能工具查账（Harness）：多轮上下文、进度气泡与 SSE 流式消费（100% 纯 DOM） ──

    function buildHarnessChatHistory() {
      // 仅取当前激活角色视角（lensKey 隔离）最近 6 轮的纯文本；切角色/清屏时随对话记录一并清空
      const bucket = lensTranscripts.get(getCurrentLensKey());
      const entries = bucket && Array.isArray(bucket.entries) ? bucket.entries : [];
      const maxItems = HARNESS_HISTORY_MAX_TURNS * 2;
      const picked = [];
      for (let i = Math.max(0, entries.length - maxItems); i < entries.length; i += 1) {
        const ent = entries[i];
        if (!ent) continue;
        if (ent.kind === "user") {
          const txt = String(ent.text || "").trim().slice(0, 600);
          if (txt) picked.push({ role: "user", content: txt });
        } else if (ent.kind === "bot" && ent.data && typeof ent.data === "object") {
          if (ent.data.engine_mode === "permission_denied") continue;
          const parts = [];
          if (ent.data.reply) parts.push(String(ent.data.reply));
          if (Array.isArray(ent.data.bullets)) {
            ent.data.bullets.slice(0, 3).forEach((b) => parts.push(String(b)));
          }
          const txt = parts.join("；").slice(0, HARNESS_HISTORY_MAX_CHARS);
          if (txt) picked.push({ role: "assistant", content: txt });
        }
      }
      return picked.slice(-HARNESS_HISTORY_MAX_ITEMS);
    }

    function isPureHarnessActive() {
      return Boolean(
        !isDemoMode() &&
          !isOfflineStandalone() &&
          cloudStatus &&
          cloudStatus.byok_harness_enabled &&
          !isRestrictedLensActive() &&
          getActiveLensRole() !== "sales",
      );
    }

    function shouldUseHarnessStream(reqBody) {
      if (!isPureHarnessActive() || !reqBody) return false;
      const channel = reqBody.advisor_channel || "auto";
      return Boolean(
        (channel === "auto" || channel === "byok") &&
          reqBody.trigger_source !== "user_confirmed" &&
          reqBody.forbid_remote !== true,
      );
    }

    function appendHarnessProgressRow(initialMessage) {
      if (!msgListEl) return null;
      const row = el("div", "zk-msg zk-msg-bot zk-msg-harness");
      const avWrap = el("div", "zk-msg-av");
      avWrap.appendChild(makeAvatarImg("zk-av-img", 30));
      row.appendChild(avWrap);
      const bubble = el("div", "zk-bubble zk-bubble-bot zk-harness-bubble");
      const statusNode = el("div", "zk-harness-status", initialMessage || "正在准备智能工具查账…");
      bubble.appendChild(statusNode);
      const stepList = el("ul", "zk-harness-steps");
      bubble.appendChild(stepList);
      row.appendChild(bubble);
      msgListEl.appendChild(row);
      scrollToBottom();
      const pendingByTool = new Map();
      let lastStarted = null;
      const markStep = (li, state, durationMs) => {
        const ico = li.firstChild;
        if (ico) {
          ico.className = `zk-harness-step-ico is-${state}`;
          ico.textContent = state === "done" ? "完成" : state === "failed" ? "未执行" : "进行中";
        }
        li.className = `zk-harness-step is-${state}`;
        if (typeof durationMs === "number" && Number.isFinite(durationMs)) {
          li.appendChild(
            el("span", "zk-harness-step-dur", ` · ${Math.max(0, Math.round(durationMs))}ms`),
          );
        }
        scrollToBottom();
      };
      return {
        row,
        setStatus(message) {
          statusNode.textContent = String(message || "");
          scrollToBottom();
        },
        startStep(ev) {
          const raw = String((ev && (ev.message || ev.label)) || "查账");
          const li = el("li", "zk-harness-step is-running");
          li.appendChild(el("span", "zk-harness-step-ico is-running", "进行中"));
          li.appendChild(el("span", "zk-harness-step-txt", raw.endsWith("…") ? raw : `正在${raw}…`));
          stepList.appendChild(li);
          const toolName = String((ev && ev.tool) || "");
          if (!pendingByTool.has(toolName)) pendingByTool.set(toolName, []);
          pendingByTool.get(toolName).push(li);
          lastStarted = li;
          scrollToBottom();
        },
        doneStep(ev) {
          const toolName = String((ev && ev.tool) || "");
          const waiting = pendingByTool.get(toolName);
          const li = waiting && waiting.length ? waiting.shift() : lastStarted;
          lastStarted = null;
          if (!li) return;
          const ok = Boolean(ev && ev.ok);
          markStep(li, ok ? "done" : "failed", ev && ev.duration_ms);
          if (ev && ev.summary && !ok) {
            li.appendChild(el("span", "zk-harness-step-note", `（${ev.summary}）`));
          }
        },
        remove() {
          if (row.parentNode && typeof row.parentNode.removeChild === "function") {
            row.parentNode.removeChild(row);
          } else if (typeof row.remove === "function") {
            row.remove();
          }
        },
      };
    }

    // 流式结果状态：final 正常拿到 final；fallback 仅限明确 404/405/501；
    // cancelled、timeout、网络异常、heartbeat 后断连、响应丢失与 http_error 一律不得重放同步 /chat。
    const HARNESS_STREAM_FINAL = "final";
    const HARNESS_STREAM_FALLBACK = "fallback";
    const HARNESS_STREAM_CANCELLED = "cancelled";
    const HARNESS_STREAM_TIMEOUT = "timeout";
    const HARNESS_STREAM_HTTP_ERROR = "http_error";
    // 仅这些状态码代表「服务端没有流式接口」；429/5xx/401/403 说明请求已到达服务端，严禁自动重放
    const HARNESS_STREAM_FALLBACK_STATUSES = [404, 405, 501];
    const HARNESS_STREAM_STALE_WATCH_MS = 400;
    const HARNESS_STREAM_TIMEOUT_MESSAGE = "智能工具查账超时，请稍后重试或缩小问题范围";

    function createAdvisorRequestId() {
      let raw = "";
      try {
        if (global.crypto && typeof global.crypto.randomUUID === "function") {
          raw = global.crypto.randomUUID();
        }
      } catch (_e) {
        raw = "";
      }
      if (!raw) {
        raw = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}-${Math.random()
          .toString(36)
          .slice(2)}`;
      }
      return `turn_${String(raw).replace(/[^A-Za-z0-9_-]/g, "")}`.slice(0, 64);
    }

    function readStreamHttpMessage(resp) {
      const status = resp && resp.status ? Number(resp.status) : 0;
      const fallback = `HTTP ${status || ""}`.trim();
      if (resp && typeof resp.json === "function") {
        try {
          return resp
            .json()
            .then((j) => {
              const detail = j && j.detail;
              if (typeof detail === "string" && detail) return detail;
              if (detail && typeof detail === "object" && detail.message) return String(detail.message);
              return fallback;
            })
            .catch(() => fallback);
        } catch (_e) {
          return Promise.resolve(fallback);
        }
      }
      return Promise.resolve(fallback);
    }

    function harnessHttpErrorMessage(status, rawMessage) {
      const msg = String(rawMessage || "").trim();
      if (status === 429) return msg && msg !== "HTTP 429" ? msg : "提问过于频繁，请稍后再试";
      if (status === 401 || status === 403) {
        return msg && msg.indexOf("HTTP") !== 0 ? msg : "会话或权限校验未通过，请刷新页面后重试";
      }
      if (msg && msg.indexOf("HTTP") !== 0) return msg;
      return "智能工具查账服务暂不可用，请稍后重试";
    }

    async function consumeHarnessChatStream(url, payload, progress, isStale) {
      // 逐行解析 SSE（event: / data:）；只有明确 404/405/501 才返回 fallback
      if (typeof global.fetch !== "function") {
        return {
          status: HARNESS_STREAM_HTTP_ERROR,
          message: "当前浏览器无法发起流式查询，请刷新或更换浏览器后重试",
        };
      }
      const api = getApi();
      const headers = { "Content-Type": "application/json", "X-SMB-CSRF": "1" };
      const build = api && typeof api.cockpitBuild === "string" ? api.cockpitBuild : "";
      if (build && !global.__SMB_OFFLINE_STANDALONE__) headers["X-Cockpit-Build"] = build;
      const streamUrl = api && typeof api.withDemo === "function" ? api.withDemo(url) : url;
      const hasAbort = typeof AbortController === "function";
      const ctrl = hasAbort ? new AbortController() : null;
      let timedOut = false;
      let staleAbort = false;
      let reader = null;
      const timer = ctrl
        ? setTimeout(() => {
            timedOut = true;
            try {
              ctrl.abort();
            } catch (_e) {
              /* ignore */
            }
          }, HARNESS_STREAM_TIMEOUT_MS)
        : null;
      // 登出 / 切角色 / 被新请求覆盖时立即中止读取并取消流，不等下一个数据块
      const staleWatch =
        ctrl && typeof setInterval === "function"
          ? setInterval(() => {
              if (staleAbort || !ctrl) return;
              let stale = false;
              try {
                stale = typeof isStale === "function" && isStale();
              } catch (_e) {
                stale = false;
              }
              if (stale) {
                staleAbort = true;
                try {
                  ctrl.abort();
                } catch (_e) {
                  /* ignore */
                }
              }
            }, HARNESS_STREAM_STALE_WATCH_MS)
          : null;
      const fetchOpts = { method: "POST", headers, credentials: "same-origin", body: JSON.stringify(payload) };
      if (ctrl) fetchOpts.signal = ctrl.signal;
      let finalData = null;
      let streamError = "";
      const cancelReader = () => {
        if (!reader || typeof reader.cancel !== "function") return;
        try {
          const p = reader.cancel();
          if (p && typeof p.catch === "function") p.catch(() => {});
        } catch (_e) {
          /* ignore */
        }
      };
      const settle = (outcome) => {
        if (ctrl) {
          try {
            ctrl.abort();
          } catch (_e) {
            /* ignore */
          }
        }
        cancelReader();
        return outcome;
      };
      const isCancelledNow = () => {
        if (staleAbort) return true;
        try {
          return Boolean(typeof isStale === "function" && isStale());
        } catch (_e) {
          return false;
        }
      };
      const handleFrame = (frame) => {
        let eventName = "";
        const dataLines = [];
        String(frame || "").split(/\r?\n/).forEach((line) => {
          if (!line || line.charAt(0) === ":") return;
          if (line.indexOf("event:") === 0) eventName = line.slice(6).trim();
          else if (line.indexOf("data:") === 0) dataLines.push(line.slice(5).replace(/^ /, ""));
        });
        if (!dataLines.length) return;
        let evt = null;
        try {
          evt = JSON.parse(dataLines.join("\n"));
        } catch (_e) {
          return;
        }
        if (!evt || typeof evt !== "object") return;
        const type = String(evt.type || eventName || "");
        if (type === "status") {
          progress.setStatus(evt.message || "正在查账…");
        } else if (type === "tool_start") {
          progress.startStep(evt);
        } else if (type === "tool_done") {
          progress.doneStep(evt);
        } else if (type === "final") {
          finalData = evt.response && typeof evt.response === "object" ? evt.response : null;
        } else if (type === "error") {
          streamError = String(evt.message || "查询失败");
        }
      };
      try {
        const resp = await fetch(streamUrl, fetchOpts);
        if (!resp) {
          throw new Error("连接中断，未取得完整结果，请稍后重试");
        }
        if (!resp.ok || !resp.body || typeof resp.body.getReader !== "function") {
          if (!resp.ok && HARNESS_STREAM_FALLBACK_STATUSES.indexOf(resp.status) >= 0) {
            return settle({ status: HARNESS_STREAM_FALLBACK, reason: "stream_unsupported" });
          }
          if (!resp.ok) {
            const rawMsg = await readStreamHttpMessage(resp);
            return settle({
              status: HARNESS_STREAM_HTTP_ERROR,
              httpStatus: resp.status,
              message: harnessHttpErrorMessage(resp.status, rawMsg),
            });
          }
          return settle({
            status: HARNESS_STREAM_HTTP_ERROR,
            httpStatus: resp.status,
            message: "流式响应不可读取，请稍后使用同一提问重试",
          });
        }
        // 与 api.js 同源：流式响应同样要响应页面版本过期头，交由统一防循环刷新逻辑处理
        if (
          resp.headers &&
          typeof resp.headers.get === "function" &&
          resp.headers.get("X-Cockpit-Assets-Stale") === "1" &&
          !global.__SMB_OFFLINE_STANDALONE__ &&
          api &&
          typeof api.handleStaleAssets === "function"
        ) {
          api.handleStaleAssets(resp.headers.get("X-Cockpit-Build-Expected") || "", false);
        }
        reader = resp.body.getReader();
        const decoder = typeof TextDecoder === "function" ? new TextDecoder("utf-8") : null;
        let buffer = "";
        for (;;) {
          const chunk = await reader.read();
          if (!chunk || chunk.done) break;
          buffer += decoder ? decoder.decode(chunk.value, { stream: true }) : String(chunk.value);
          for (;;) {
            const sep = buffer.indexOf("\n\n");
            if (sep === -1) break;
            handleFrame(buffer.slice(0, sep));
            buffer = buffer.slice(sep + 2);
          }
          if (finalData || streamError) break;
          if (isCancelledNow()) break;
        }
        if (isCancelledNow()) {
          return settle({ status: HARNESS_STREAM_CANCELLED });
        }
        if (timedOut) {
          return settle({ status: HARNESS_STREAM_TIMEOUT, message: HARNESS_STREAM_TIMEOUT_MESSAGE });
        }
        if (!finalData && !streamError && buffer.trim()) handleFrame(buffer);
        if (streamError) {
          const streamErr = new Error(streamError);
          streamErr.fromStream = true;
          throw streamErr;
        }
        if (finalData) {
          return settle({ status: HARNESS_STREAM_FINAL, data: finalData });
        }
        // 流正常结束却没有任何 final：服务端已受理过请求，不得重放，交调用方按错误提示
        const incomplete = new Error("连接中断，未取得完整结果，请稍后重试");
        incomplete.fromStream = true;
        throw incomplete;
      } catch (err) {
        if (isCancelledNow()) {
          return settle({ status: HARNESS_STREAM_CANCELLED });
        }
        if (timedOut || (err && err.name === "AbortError")) {
          return settle({ status: HARNESS_STREAM_TIMEOUT, message: HARNESS_STREAM_TIMEOUT_MESSAGE });
        }
        settle(null);
        // 任意网络失败都可能发生在服务端受理之后，严禁自动再次 POST
        throw err;
      } finally {
        if (timer) clearTimeout(timer);
        if (staleWatch && typeof clearInterval === "function") clearInterval(staleWatch);
      }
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
          request_id: createAdvisorRequestId(),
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

      const unlocks = parseExplicitRestrictionUnlocks(text);
      const latestChk = validateCardOrigin(latestCardOrigin, true);
      const latestRemainsRemoteLocked = Boolean(
        latestChk.ok &&
          latestCardOrigin &&
          latestCardOrigin.forbidRemote &&
          !unlocks.unlockRemote,
      );
      const latestRemainsPaidLocked = Boolean(
        latestChk.ok &&
          latestCardOrigin &&
          latestCardOrigin.forbidPaid &&
          !unlocks.unlockPaid,
      );
      const latestHasActiveLock = Boolean(
        !unlocks.topicReset && (latestRemainsRemoteLocked || latestRemainsPaidLocked),
      );
      const isExplicitNewTopic =
        !isExplicitCardClick &&
        (unlocks.topicReset ||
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
      // 必须在写入本轮提问之前取历史，避免把当前问题重复塞进 chat_history
      const pendingChatHistory = buildHarnessChatHistory();
      appendUserBubble(text);
      if (inputEl) {
        inputEl.value = "";
        inputEl.style.height = "";
      }

      sending = true;
      if (sendBtnEl) sendBtnEl.disabled = true;
      const typingNode = appendTypingBubble();
      let progressRow = null;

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
        const rawSelChannel = selectedChannel || "auto";
        const pureHarnessTurn = Boolean(
          isPureHarnessActive() && (rawSelChannel === "auto" || rawSelChannel === "byok"),
        );
        const cardClickLocal = Boolean(
          isExplicitCardClick && sourceOrigin && sourceOrigin.channel === "local",
        );
        const originForbidsRemote = Boolean(
          curTextDir.forbidRemote ||
            (!pureHarnessTurn &&
              !unlocks.unlockRemote &&
              (cardClickLocal || (inheritedOrigin && inheritedOrigin.forbidRemote))),
        );
        const originForbidsPaid = Boolean(
          curTextDir.forbidPaid ||
            (!unlocks.unlockPaid && inheritedOrigin && inheritedOrigin.forbidPaid),
        );
        const originForbidsPolish = Boolean(
          originForbidsRemote ||
            originForbidsPaid ||
            (!(unlocks.unlockRemote && unlocks.unlockPaid) &&
              inheritedOrigin &&
              inheritedOrigin.forbidPolish),
        );
        const effChannel = originForbidsRemote
          ? "local"
          : !pureHarnessTurn &&
              originForbidsPaid &&
              (rawSelChannel === "cloud_expert" || rawSelChannel === "cloud_standard")
            ? "auto"
            : rawSelChannel;
        const payload = {
          message: text,
          request_id: createAdvisorRequestId(),
          allow_llm_polish:
            effChannel !== "local" &&
            !originForbidsRemote &&
            (pureHarnessTurn || (!originForbidsPaid && !originForbidsPolish)),
          advisor_channel: effChannel,
        };
        if (isExplicitCardClick) payload.origin_source = "card";
        if (explicitIntent) payload.intent = explicitIntent;
        if (followupFocus) payload.followup_focus = String(followupFocus);
        if (originForbidsRemote) payload.forbid_remote = true;
        if (!pureHarnessTurn && originForbidsPaid) payload.forbid_paid = true;
        if (!pureHarnessTurn && originForbidsPolish) payload.forbid_polish = true;
        if (inheritedOrigin && !pureHarnessTurn) {
          payload.prev_intent = inheritedOrigin.intent;
          payload.prev_turn_ts = inheritedOrigin.turnTs;
          if (inheritedOrigin.queryScope) {
            payload.prev_scope = clonePlainObject(inheritedOrigin.queryScope);
            if (unlocks.unlockRemote) {
              payload.prev_scope.forbid_remote = false;
            }
            if (unlocks.unlockPaid) {
              payload.prev_scope.forbid_paid = false;
            }
            if (!originForbidsRemote && !originForbidsPaid && unlocks.unlockRemote && unlocks.unlockPaid) {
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
        // Pure Harness 只受显式禁外发与通道门禁约束；仅明确 404/405/501 可回落同步 /chat
        const useHarnessStream = shouldUseHarnessStream(payload);
        const myLensKey = getCurrentLensKey();
        const turnStale = () =>
          isLoggingOut ||
          myReqSeq !== activeReqSeq ||
          myEpoch !== sessionEpoch ||
          myLensKey !== getCurrentLensKey();
        const removeTransientBubbles = () => {
          if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
          if (progressRow) {
            progressRow.remove();
            progressRow = null;
          }
        };
        let res = null;
        let syncFallback = true;
        let turnCancelled = false;
        if (useHarnessStream) {
          syncFallback = false;
          if (pendingChatHistory.length) payload.chat_history = pendingChatHistory;
          if (typingNode && typingNode.parentNode) typingNode.parentNode.removeChild(typingNode);
          progressRow = appendHarnessProgressRow();
          if (progressRow) {
            const outcome = await consumeHarnessChatStream(
              `/api/workbench/advisor/chat/stream${qs}`,
              payload,
              progressRow,
              turnStale,
            );
            const streamStatus = outcome && outcome.status ? outcome.status : "";
            if (streamStatus === HARNESS_STREAM_FINAL) {
              res = outcome.data;
            } else if (turnStale() || streamStatus === HARNESS_STREAM_CANCELLED) {
              // 登出 / 切角色 / 被新请求覆盖：既不渲染旧结果，也绝不重放同步 /chat
              turnCancelled = true;
            } else if (streamStatus === HARNESS_STREAM_FALLBACK) {
              syncFallback = true;
            } else {
              // 超时 / 429 / 5xx / 权限失败：请求已被服务端受理或被限流，严禁自动重放同步 /chat
              const streamFailure = new Error(
                (outcome && outcome.message) || "智能工具查账未完成，请稍后重试",
              );
              streamFailure.status = (outcome && outcome.httpStatus) || 0;
              throw streamFailure;
            }
          } else {
            throw new Error("无法初始化流式查询进度，请刷新页面后重试");
          }
        }
        if (turnCancelled) {
          removeTransientBubbles();
          return;
        }
        if (syncFallback) {
          if (progressRow) progressRow.setStatus("改用标准通道查询…");
          res = await api.post(`/api/workbench/advisor/chat${qs}`, payload);
        }
        removeTransientBubbles();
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
        if (progressRow) {
          progressRow.remove();
          progressRow = null;
        }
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
        if (
          !isMembershipMcpMode(cloudStatus) &&
          cloudStatus &&
          cloudStatus.activated &&
          cloudStatus.eligible_for_cloud !== false
        ) {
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
      rememberedJobOrigFilters.clear();
      renderWelcomeMessage();
      renderCloudBar();
      close();
    }

    function init(options) {
      isLoggingOut = false;
      clearAllLensTranscripts();
      closeCloudModal();
      cloudStatusReqSeq += 1;
      cloudStatus = null;
      rememberedJobOrigFilters.clear();
      ctx = options || {};
      activeRole = getEffectiveRole();
      selectedRoleLens = "";
      ensureMounted();
      updateHeaderBadges();
      renderWelcomeMessage();
      renderCloudBar();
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
        rememberedJobOrigFilters.clear();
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
