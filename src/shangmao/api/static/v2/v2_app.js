(function () {
  "use strict";

  const { escHtml, get, post, withDemo } = window.SMBAPI;
  let demoMode = Boolean(window.SMBAPI && window.SMBAPI.isDemoQuery);

  function clearEl(el) {
    if (typeof el.replaceChildren === "function") el.replaceChildren();
    else while (el.firstChild) el.removeChild(el.firstChild);
  }
  function appendKids(el, kids) {
    for (const k of kids.flat(Infinity)) {
      if (k == null || k === false || k === true) continue;
      if (typeof k === "string" || typeof k === "number") {
        if (typeof document.createTextNode === "function") {
          el.appendChild(document.createTextNode(String(k)));
        } else {
          const t = document.createElement("span");
          t.textContent = String(k);
          el.appendChild(t);
        }
      } else {
        el.appendChild(k);
      }
    }
  }
  function h(tag, attrs, ...children) {
    const el = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach((k) => {
        const v = attrs[k];
        if (v == null || v === false) return;
        if (k === "class") el.className = v;
        else if (k === "style") Object.keys(v).forEach((p) => { el.style[p] = v[p]; });
        else if (typeof el.setAttribute === "function") el.setAttribute(k, v === true ? "" : v);
        else el[k] = v;
      });
    }
    appendKids(el, children);
    return el;
  }
  function frag(...children) {
    const f = document.createDocumentFragment();
    appendKids(f, children);
    return f;
  }
  function mount(el, ...children) {
    clearEl(el);
    appendKids(el, children);
  }
  function txt(v) { return v == null ? "" : String(v); }
  function missBox(title, text) {
    return h("div", { class: "miss-box" }, h("h4", null, title), text ? h("p", null, text) : null);
  }
  function td(...children) { return h("td", null, children); }
  function tdl(...children) { return h("td", { class: "l" }, children); }
  function th(label) { return h("th", null, label); }
  function thl(label) { return h("th", { class: "l" }, label); }
  function table(headRow, bodyRows) {
    return h("div", { class: "tw" }, h("table", null, h("thead", null, headRow), h("tbody", null, bodyRows)));
  }
  function joinKids(items, sep) {
    const out = [];
    items.forEach((it, i) => { if (i) out.push(sep); out.push(it); });
    return out;
  }
  const BLOCKED_TAGS = new Set(["SCRIPT", "STYLE", "IFRAME", "OBJECT", "EMBED", "LINK", "META", "BASE", "FORM", "TEMPLATE"]);
  const URL_ATTRS = new Set(["href", "src", "xlink:href", "action", "poster", "background"]);
  function isSafeUrl(v) {
    const s = String(v == null ? "" : v).trim().toLowerCase();
    if (s.startsWith("data:image/")) return true;
    return !/^(javascript|vbscript|data)\s*:/.test(s);
  }
  function sanitizeNode(node) {
    if (node.nodeType === 3 || node.nodeType === 8) return true;
    if (node.nodeType !== 1) return false;
    if (BLOCKED_TAGS.has(String(node.tagName || "").toUpperCase())) return false;
    Array.from(node.attributes || []).forEach((a) => {
      const name = String(a.name || "").toLowerCase();
      if (name.startsWith("on") || name === "srcdoc" || (URL_ATTRS.has(name) && !isSafeUrl(a.value))) {
        node.removeAttribute(a.name);
      }
    });
    Array.from(node.childNodes || []).forEach((c) => {
      if (!sanitizeNode(c)) node.removeChild(c);
    });
    return true;
  }
  function nodesFromHtml(html) {
    if (html == null || html === "") return [];
    if (typeof DOMParser !== "function") return [h("p", null, String(html))];
    const parsed = new DOMParser().parseFromString(String(html), "text/html");
    const out = [];
    Array.from(parsed.body.childNodes).forEach((c) => {
      if (sanitizeNode(c)) out.push(c);
    });
    return out;
  }

  function applyServerDemoMode(isDemo) {
    if (typeof isDemo !== "boolean") return;
    demoMode = isDemo;
    if (window.SMBAPI && typeof window.SMBAPI.setServerDemoMode === "function") {
      window.SMBAPI.setServerDemoMode(isDemo);
    }
  }

  const TABS = [
    { id: "today", label: "今日要办", roles: null },
    { id: "waterfall", label: "L1 毛利瀑布", roles: ["boss", "finance", "admin"] },
    { id: "finance", label: "Wave 1/2 业财与验收", roles: ["boss", "finance", "admin"] },
    { id: "health", label: "安全带/主数据/临期", roles: ["boss", "finance", "ops", "scm", "admin"] },
    { id: "sandbox", label: "历史沙盘试算", roles: ["boss", "finance"] },
    { id: "evolution", label: "自学习进化卡", roles: ["boss", "finance", "ops", "admin"] },
    { id: "judgment_kb", label: "角色与判断库", roles: null },
    { id: "config", label: "生效参数与预演", roles: null },
  ];
  const INVARIANTS = {
    sf_01: "应收超账期或授信击穿",
    sf_02: "收款与核销缺口",
    sf_03: "大额负库存",
    sf_04: "大额退货或跨月红冲",
    sf_05: "过期政策仍在成交",
    sf_06: "成本倒挂与临期预警",
  };
  const TIER_LABELS = {
    expired: "已过期(≤0天)",
    ratio_breach: "剩余占比越线",
    tier_30d: "紧急(≤30天)",
    tier_45d: "关注(31-45天)",
    tier_60d: "预警(46-60天)",
    damaged_isolated: "残次仓隔离",
  };
  const state = {
    role: null,
    userId: null,
    todayAsOf: null,
    active: null,
    charts: {},
    defaultPeriodStart: "",
    defaultPeriodEnd: "",
    defaultAsOf: "",
    filters: {
      period_start: "",
      period_end: "",
      as_of_date: "",
      preset: "",
    },
  };

  function addIsoDays(isoDate, deltaDays) {
    if (!isoDate) return "";
    const parts = String(isoDate).split("-").map(Number);
    if (parts.length !== 3 || parts.some((n) => !Number.isFinite(n))) return "";
    const dt = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2] + deltaDays));
    const y = dt.getUTCFullYear();
    const m = String(dt.getUTCMonth() + 1).padStart(2, "0");
    const d = String(dt.getUTCDate()).padStart(2, "0");
    return `${y}-${m}-${d}`;
  }

  function syncV2PeriodBarUI() {
    const psEl = $("v2-period-start");
    const peEl = $("v2-period-end");
    const badge = $("v2-period-badge");
    const inclEnd =
      state.filters.as_of_date ||
      (state.filters.period_end ? addIsoDays(state.filters.period_end, -1) : "");
    if (psEl && state.filters.period_start) psEl.value = state.filters.period_start;
    if (peEl && inclEnd) peEl.value = inclEnd;
    if (badge) {
      if (state.filters.preset === "7d") {
        badge.textContent = `当前参谋与面板口径：近 7 天（截至 ${inclEnd || state.defaultAsOf || "—"}）`;
      } else if (state.filters.preset === "30d") {
        badge.textContent = `当前参谋与面板口径：近 30 天（截至 ${inclEnd || state.defaultAsOf || "—"}）`;
      } else if (state.filters.period_start && inclEnd) {
        badge.textContent = `当前参谋与面板口径：${state.filters.period_start} ~ ${inclEnd}`;
      } else {
        badge.textContent = "跟随账本最新有效账期";
      }
    }
    const activePreset = state.filters.preset || (state.filters.period_start === state.defaultPeriodStart ? "default" : "");
    document.querySelectorAll("[data-v2-preset]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.getAttribute("data-v2-preset") === activePreset);
    });
  }

  function applyV2GlobalDateRange(ps, inclEnd, preset) {
    if (preset === "7d" || preset === "30d") {
      const anchor = state.defaultAsOf || todayIso();
      const span = preset === "7d" ? 6 : 29;
      state.filters = {
        period_start: addIsoDays(anchor, -span),
        period_end: addIsoDays(anchor, 1),
        as_of_date: anchor,
        preset,
      };
    } else if (preset === "default") {
      state.filters = {
        period_start: state.defaultPeriodStart,
        period_end: state.defaultPeriodEnd,
        as_of_date: state.defaultAsOf,
        preset: "",
      };
    } else {
      if (!ps || !inclEnd || ps > inclEnd) {
        showMsg("起始日期不能晚于截止日期。", "err");
        return false;
      }
      state.filters = {
        period_start: ps,
        period_end: addIsoDays(inclEnd, 1),
        as_of_date: inclEnd,
        preset: "",
      };
    }
    clearMsg();
    const asOfVal = state.filters.as_of_date || state.defaultAsOf;
    if (asOfVal) {
      if ($("today-asof")) $("today-asof").value = asOfVal;
      if ($("hf-asof")) $("hf-asof").value = asOfVal;
      if ($("rt-asof")) $("rt-asof").value = asOfVal;
    }
    syncV2PeriodBarUI();
    if (state.active === "today") loadToday();
    else if (state.active === "health") loadHealth();
    return true;
  }

  const $ = (id) => document.getElementById(id);
  const main = $("v2-main");
  const nav = $("v2-nav");

  const PILL_CLS_ALLOW = new Set(["p-r", "p-o", "p-g", "p-b", "p-n"]);
  function showMsg(text, kind) {
    const box = $("v2-msg");
    box.className = `v2-msg ${kind === "ok" || kind === "err" ? kind : ""}`;
    box.textContent = text == null ? "" : String(text);
  }
  function clearMsg() { $("v2-msg").className = "v2-msg hidden"; }
  function errMsg(err) { return err && err.message ? String(err.message) : String(err); }
  function redirectToLoginIfUnauth(err) {
    const msg = errMsg(err);
    const isUnauth =
      err &&
      (err.status === 401 ||
        (err.status === 403 &&
          (!state.role || /需要已认证|尚未登录|会话/.test(msg))) ||
        /401|未登录|登录已失效|过期/.test(msg));
    if (
      !demoMode &&
      isUnauth &&
      typeof window !== "undefined" &&
      window.location &&
      typeof window.location.replace === "function"
    ) {
      const nextUrl = encodeURIComponent(window.location.pathname + window.location.search);
      window.location.replace(`/login?next=${nextUrl}`);
      return true;
    }
    return false;
  }
  function fmtCents(c) {
    if (c == null || c === "") return "—";
    const n = Number(c);
    return Number.isFinite(n) ? (n / 100).toFixed(2) : "—";
  }
  function fmtPct(s) {
    if (s == null || s === "") return "—";
    const n = Number(s);
    return Number.isFinite(n) ? (n * 100).toFixed(2) + "%" : "—";
  }
  function pill(text, cls) {
    const safeCls = PILL_CLS_ALLOW.has(cls) ? cls : "p-n";
    const safeTxt = text == null || text === "" ? "—" : text;
    return h("span", { class: "pill " + safeCls }, safeTxt);
  }
  function sevCls(sev) {
    const s = String(sev || "").toLowerCase();
    if (s === "critical" || s === "blocking" || s === "failed" || s === "expired") return "p-r";
    if (s === "high" || s === "warning" || s === "ratio_breach" || s === "tier_30d" || s === "insufficient_data") return "p-o";
    if (s === "passed" || s === "actionable" || s === "simulated" || s === "policy_verified") return "p-g";
    if (s === "medium" || s === "tier_45d") return "p-b";
    return "p-n";
  }
  function disclosuresHtml(list) {
    if (!list || !list.length) return null;
    return h("details", { class: "card v2-disc" }, h("summary", null, `口径披露（${list.length} 条）`), h("ul", null, list.map((d) => h("li", null, txt(d)))));
  }
  function kpiGrid(pairs, cols) {
    return h("div", { class: "grid " + (cols || "g4") }, pairs.map(([l, v]) => h("div", { class: "kpi" }, h("div", { class: "lbl" }, l), h("div", { class: "val" }, v))));
  }
  function ym(d) { return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`; }
  function currMonth() { return ym(new Date()); }
  function prevMonth() { const d = new Date(); d.setDate(1); d.setMonth(d.getMonth() - 1); return ym(d); }
  function todayIso() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }
  function defaultDue(asOf) {
    const d = new Date(asOf + "T00:00:00");
    if (Number.isNaN(d.getTime())) return todayIso();
    d.setDate(d.getDate() + 7);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }

  function disposeChart(key) {
    if (state.charts[key]) {
      try { state.charts[key].dispose(); } catch (_) {}
      delete state.charts[key];
    }
  }
  function mountChart(key, domId, option) {
    disposeChart(key);
    if (typeof window.echarts === "undefined") return;
    const el = $(domId);
    if (!el) return;
    // 强制 canvas richText tooltip（无 HTML 注入面，不可被调用方覆盖）
    const safeOpt = Object.assign({}, option);
    if (safeOpt.tooltip) {
      safeOpt.tooltip = Object.assign({}, safeOpt.tooltip, { renderMode: "richText" });
    }
    const chart = window.echarts.init(el);
    chart.setOption(safeOpt);
    state.charts[key] = chart;
  }
  window.addEventListener("resize", () => {
    Object.values(state.charts).forEach((ch) => { try { ch.resize(); } catch (_) {} });
  });

  function isTabAllowed(id) {
    const tab = TABS.find((t) => t.id === id);
    if (!tab) return false;
    return !tab.roles || (state.role != null && tab.roles.includes(state.role));
  }

  function renderNav() {
    clearEl(nav);
    TABS.forEach((t) => {
      // Fail-Closed：身份未解析（state.role == null）时仅开放公开面板，绝不解锁受限面板
      const allowed = isTabAllowed(t.id);
      const cls = `${state.active === t.id ? "on" : ""} ${allowed ? "" : "locked"}`.trim();
      nav.appendChild(h("button", { type: "button", "data-tab": t.id, class: cls, disabled: !allowed },
        t.label, allowed ? null : " ", allowed ? null : h("span", { class: "lock-tag" }, "无权限")));
    });
  }

  function activate(id) {
    if (!isTabAllowed(id)) {
      renderNav();
      return;
    }
    state.active = id;
    TABS.forEach((t) => {
      const el = $("panel-" + t.id);
      if (el) el.classList.toggle("hidden", t.id !== id);
    });
    renderNav();
    if (id === "today") loadToday();
    if (id === "evolution" && window.SMBEvolution) window.SMBEvolution.load();
    if (id === "judgment_kb" && window.SMBJudgmentKB) window.SMBJudgmentKB.load();
    if (id === "config") loadConfig();
    setTimeout(() => {
      Object.values(state.charts).forEach((ch) => { try { ch.resize(); } catch (_) {} });
    }, 60);
  }

  // ---- Tab 1: 今日要办 + A/B/C 三级核验关闭 ----
  let todayReqSeq = 0;

  async function loadToday() {
    const body = $("today-body");
    const mySeq = ++todayReqSeq;
    body.className = "loading-box";
    body.textContent = "正在加载今日要办…";
    try {
      const showAll = $("today-all") && $("today-all").checked;
      const rep = await get("/api/v2/today-actions", {
        as_of_date: $("today-asof").value,
        daily_push_cap: $("today-cap").value,
        include_all: showAll ? 1 : 0,
      });
      if (mySeq !== todayReqSeq) return;
      body.className = "";
      mount(body, renderToday(rep));
    } catch (err) {
      if (mySeq !== todayReqSeq) return;
      if (redirectToLoginIfUnauth(err)) return;
      body.className = "";
      mount(body, missBox("今日要办读取受限", errMsg(err)));
    }
  }

  function verifyCloseFormHtml(item, asOf) {
    const lvl = String(item.verification_level || "C_owner_report");
    const refId = txt(item.ref_id);
    const fields = [];
    if (lvl === "A_direct_erp_doc") {
      if (item.signal_code === "sf_02") {
        fields.push(
          h("label", null, "已完成核销的收款单号（逗号分隔）", h("input", { type: "text", class: "vc-docs", placeholder: "如 PAY-2026-001" })),
          h("input", { class: "vc-dtype", type: "hidden", value: "payment" }),
          h("label", null, "核验日期", h("input", { type: "date", class: "vc-vdate", value: asOf })),
          h("span", null, "请核对账期与原销售单。核销未完成时保留待办。"),
        );
      } else {
        const defaultType = item.signal_code === "sf_03" ? "stock_count" : "sales_order";
        const optsList = [
          ["sales_order", "sales_order（销售/清库单）"],
          ["payment", "payment（收款回单）"],
          ["return_order", "return_order（退货单）"],
          ["purchase_order", "purchase_order（采购补货单）"],
          ["stock_count", "stock_count（库存盘点单）"],
          ["inventory_move", "inventory_move（库存调拨单）"],
          ["delivery", "delivery（配送出库单）"],
          ["policy", "policy（有效政策）"],
        ];
        fields.push(
          h("label", null, "ERP 核验单号（逗号分隔）", h("input", { type: "text", class: "vc-docs", placeholder: "如 PAY-2026-001" })),
          h("label", null, "ERP 单据类型", h("select", { class: "vc-dtype" },
            optsList.map(([val, lbl]) => h("option", { value: val, selected: val === defaultType }, lbl)))),
          h("label", null, "核验日期", h("input", { type: "date", class: "vc-vdate", value: asOf })),
        );
      }
    } else if (lvl === "B_indirect_observation") {
      fields.push(
        h("label", null, "服务端重算指标", h("select", { class: "vc-mkey" },
          h("option", { value: "net_sales_cents" }, "net_sales_cents（净销售额）"),
          h("option", { value: "active_store_count" }, "active_store_count（活跃店数）"),
          h("option", { value: "order_count" }, "order_count（订单数）"),
          h("option", { value: "return_count" }, "return_count（退货单数）"))),
        h("label", null, "观察天数（1~90，数值由服务端重算）", h("input", { type: "number", min: "1", max: "90", step: "1", class: "vc-days", value: "28" })),
      );
    } else {
      fields.push(
        h("label", null, "执行回报摘要（≥4字）", h("input", { type: "text", class: "vc-sum", placeholder: "如 已与厂家经理现场确认补签协议" })),
      );
    }
    return h("details", { class: "v2-close-box" }, h("summary", null, `提交 ${lvl} 核验并结案`),
      h("div", { class: "v2-form", "data-close-level": lvl, "data-close-id": refId }, fields,
        h("button", { type: "button", class: "btn-primary btn-sm", "data-act": "verify-close", "data-id": refId }, "核验关闭")));
  }

  function renderToday(rep) {
    state.userId = rep.user_id || state.userId;
    state.todayAsOf = rep.as_of_date || $("today-asof").value || todayIso();
    const items = rep.items || [];
    const totalCount = rep.total_count != null ? rep.total_count : (items.length + (rep.overflow_count || 0));
    const canCreate = ["boss", "finance", "ops", "scm", "admin"].includes(state.role) && !demoMode;
    const head = h("div", { class: "verdict" }, h("div", null,
      h("strong", null, `岗位 ${txt(rep.role)}`), ` · 截至 ${txt(rep.as_of_date)} · 展示 ${items.length}/${txt(totalCount)} 项`,
      rep.overflow_count ? `（另有 ${rep.overflow_count} 项未展开）` : null,
      rep.v2_lock_applied ? " " : null, rep.v2_lock_applied ? pill("V2.0 参数锁已生效", "p-b") : null,
      demoMode ? " " : null, demoMode ? pill("演示模式只读", "p-o") : null));
    if (!items.length) {
      return frag(head, missBox("今日暂无待办行动", "当前岗位名下没有未关闭的行动，也没有待响应的开放信号。"), disclosuresHtml(rep.disclosures));
    }
    const statusLabelMap = { open: "待接手", in_progress: "处理中", verified_closed: "已核验关闭", rejected: "已忽略", expired: "已过期" };
    const cards = items.map((item) => {
      const isAction = item.item_kind === "action";
      const refId = txt(item.ref_id);
      const kindPill = isAction ? pill("行动 #" + refId, "p-b") : pill("信号 #" + refId, "p-n");
      const statusText = item.status ? (statusLabelMap[item.status] || item.status) : "";
      const statusPill = statusText ? [" ", pill(statusText, item.status === "in_progress" ? "p-o" : "p-n")] : null;
      const due = item.due_date ? `截止 ${item.due_date}` : "待建立行动";
      const overdue = item.is_overdue ? [" ", pill("已逾期", "p-r")] : null;
      const amount = item.amount_cents != null ? ` · 涉及金额 ${fmtCents(item.amount_cents)} 元` : "";
      const ownerMeta = item.owner_user_id ? ` · 责任人 ${txt(item.owner_role)}/${txt(item.owner_user_id)}` : "";
      const optMeta = item.selected_option ? ` · 选定方案 ${txt(item.selected_option)}` : "";
      const opts = item.candidate_options || [];
      const optionsEl = opts.length
        ? h("details", null, h("summary", null, `策略卡 ${txt(item.card_id)} 候选动作（${opts.length}）`),
            h("ul", null, opts.map((o) => h("li", null, h("b", null, txt(o.option_id)), " ", txt(o.label),
              h("div", { class: "v2-note" }, `取舍：${txt(o.tradeoff)}`)))))
        : null;
      let actionsEl = null;
      if (isAction && !demoMode) {
        actionsEl = h("div", { class: "v2-actions" },
          h("button", { type: "button", class: "btn-primary btn-sm", "data-act": "ack", "data-id": refId }, "确认接手"),
          h("input", { type: "text", class: "v2-reason", "data-id": refId, placeholder: "忽略原因（必填，至少 4 字）" }),
          h("button", { type: "button", class: "btn-ghost btn-sm", "data-act": "ignore", "data-id": refId }, "忽略"),
          verifyCloseFormHtml(item, rep.as_of_date));
      } else if (!isAction && canCreate && opts.length && item.card_id) {
        actionsEl = h("div", { class: "v2-actions", "data-card": item.card_id },
          h("select", { class: "v2-opt" }, opts.map((o) => h("option", { value: o.option_id }, txt(o.label)))),
          h("input", { type: "date", class: "v2-due", value: defaultDue(rep.as_of_date) }),
          h("input", { type: "text", class: "v2-owner", value: rep.user_id, title: "责任人 user_id" }),
          h("button", { type: "button", class: "btn-ghost btn-sm", "data-act": "create", "data-id": refId }, "按策略卡创建行动"));
      }
      return h("div", { class: "card todo-item" },
        h("div", { class: "card-hd" },
          h("h3", null, kindPill, statusPill, " ", pill(item.severity || "—", sevCls(item.severity)), overdue, " ", txt(item.title)),
          h("small", null, txt(item.signal_code))),
        h("p", null, txt(item.detail)),
        h("div", { class: "card-foot" }, due, item.verification_level ? ` · 核验级 ${item.verification_level}` : "", ownerMeta, optMeta, amount),
        optionsEl, actionsEl);
    });
    return frag(head, h("div", { class: "alert-list" }, cards), disclosuresHtml(rep.disclosures));
  }

  // ---- Tab 2: L1 毛利瀑布 + ECharts 5 瀑布桥接图 ----
  function renderWaterfall(r) {
    const ok = r.computable === true;
    const kpis = [
      ["基期净销售（元）", fmtCents(r.baseline_sales_cents)],
      ["当期净销售（元）", fmtCents(r.current_sales_cents)],
      ["毛利变动（元）", fmtCents(r.delta_gross_margin_cents)],
      ["规模效应（元）", fmtCents(r.scale_effect_cents)],
      ["结构效应（元）", fmtCents(r.mix_effect_cents)],
      ["毛利率效应（元）", fmtCents(r.margin_rate_effect_cents)],
      ["基期毛利率", fmtPct(r.baseline_margin_rate)],
      ["当期毛利率", fmtPct(r.current_margin_rate)],
    ];
    const chartsEl = ok
      ? h("div", { class: "v2-chart-grid" },
          h("div", { class: "v2-chart-card" }, h("h4", null, "L1 三因子毛利变动桥接瀑布（元，精确守恒）"), h("div", { id: "ch-wf-bridge", class: "v2-chart" })),
          h("div", { class: "v2-chart-card" }, h("h4", null, "主要切分桶毛利变动（元，Top 12）"), h("div", { id: "ch-wf-buckets", class: "v2-chart" })))
      : null;
    const buckets = r.bucket_details || [];
    const tableEl = buckets.length
      ? table(
          h("tr", null, thl("切分桶"), th("基期销售（元）"), th("当期销售（元）"), th("基期毛利（元）"), th("当期毛利（元）"), th("毛利变动（元）")),
          buckets.map((b) => h("tr", null,
            tdl(b.bucket_key), td(fmtCents(b.baseline_sales_cents)), td(fmtCents(b.current_sales_cents)),
            td(fmtCents(b.baseline_gross_margin_cents)), td(fmtCents(b.current_gross_margin_cents)), td(fmtCents(b.delta_gross_margin_cents)))))
      : null;
    const meta = h("div", { class: "v2-note" },
      `维度 ${txt(r.split_dimension)} · 基期 ${txt(r.baseline_period)} · 当期 ${txt(r.current_period)} · 缺有效成本行 ${txt(r.missing_cost_line_count)} · 跨期红冲 ${txt(r.cross_period_reversal_count)} · 未关联红冲 ${txt(r.unlinked_reversal_count)} · 舍入调平 ${txt(r.rounding_adjustment_cents)} 分`,
      r.v2_lock_applied ? " · " : null, r.v2_lock_applied ? pill("V2.0 参数锁已生效", "p-b") : null);
    return frag(
      h("div", { class: "verdict" }, pill(r.status, ok ? "p-g" : "p-o"), h("div", null, txt(r.summary_text))),
      kpiGrid(kpis), chartsEl, meta, tableEl, disclosuresHtml(r.disclosures));
  }

  function drawWaterfallCharts(r) {
    if (!r || r.computable !== true) {
      disposeChart("wf_bridge"); disposeChart("wf_buckets");
      return;
    }
    const bGm = Number(r.baseline_gross_margin_cents || 0) / 100;
    const sc = Number(r.scale_effect_cents || 0) / 100;
    const mx = Number(r.mix_effect_cents || 0) / 100;
    const mr = Number(r.margin_rate_effect_cents || 0) / 100;
    const cGm = Number(r.current_gross_margin_cents || 0) / 100;

    const s1 = bGm + sc;
    const s2 = s1 + mx;
    const helper = [0, Math.min(bGm, s1), Math.min(s1, s2), Math.min(s2, cGm), 0];
    const bars = [
      { value: Number(bGm.toFixed(2)), itemStyle: { color: "#4f46e5" } },
      { value: Number(Math.abs(sc).toFixed(2)), itemStyle: { color: sc >= 0 ? "#16a34a" : "#dc2626" }, _raw: sc },
      { value: Number(Math.abs(mx).toFixed(2)), itemStyle: { color: mx >= 0 ? "#16a34a" : "#dc2626" }, _raw: mx },
      { value: Number(Math.abs(mr).toFixed(2)), itemStyle: { color: mr >= 0 ? "#16a34a" : "#dc2626" }, _raw: mr },
      { value: Number(cGm.toFixed(2)), itemStyle: { color: "#0f766e" } },
    ];
    mountChart("wf_bridge", "ch-wf-bridge", {
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: (params) => {
          const p = params.find((x) => x.seriesName === "金额");
          if (!p) return "";
          const raw = p.data && p.data._raw !== undefined ? p.data._raw : p.value;
          return `${escHtml(p.name)}：${Number(raw).toFixed(2)} 元`;
        },
      },
      grid: { left: 56, right: 16, top: 24, bottom: 32 },
      xAxis: { type: "category", data: ["基期毛利", "规模效应", "结构效应", "毛利率效应", "当期毛利"] },
      yAxis: { type: "value", name: "元" },
      series: [
        { name: "基准垫高", type: "bar", stack: "wf", silent: true, itemStyle: { color: "transparent" }, data: helper.map((v) => Number(v.toFixed(2))) },
        { name: "金额", type: "bar", stack: "wf", barMaxWidth: 44, data: bars },
      ],
    });

    const buckets = [...(r.bucket_details || [])]
      .sort((a, b) => Math.abs(Number(b.delta_gross_margin_cents || 0)) - Math.abs(Number(a.delta_gross_margin_cents || 0)))
      .slice(0, 12)
      .reverse();
    mountChart("wf_buckets", "ch-wf-buckets", {
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      grid: { left: 110, right: 20, top: 16, bottom: 28 },
      xAxis: { type: "value", name: "变动(元)" },
      yAxis: { type: "category", data: buckets.map((b) => String(b.bucket_key || "")) },
      series: [{
        name: "毛利变动",
        type: "bar",
        data: buckets.map((b) => {
          const v = Number((Number(b.delta_gross_margin_cents || 0) / 100).toFixed(2));
          return { value: v, itemStyle: { color: v >= 0 ? "#16a34a" : "#dc2626" } };
        }),
      }],
    });
  }

  // ---- Tab 3: Wave 1/2 业财 + 影子验收 ----
  function renderVoucherAudit(r) {
    const v = r.voucher_conservation || {};
    const d = r.double_counting;
    const balanced = v.balanced_vouchers || [];
    const imbalanced = v.imbalanced_vouchers || [];
    const indeterminate = v.indeterminate_vouchers || [];
    const kpis = [
      ["审计凭证数", txt(v.audited_voucher_count)],
      ["平衡", String(balanced.length)],
      ["异常", String(imbalanced.length)],
      ["待核可见性", String(indeterminate.length)],
      ["无凭证号行（跳过）", txt(v.skipped_no_voucher_row_count)],
    ];
    const allVouchers = [...imbalanced, ...indeterminate, ...balanced];
    const tableEl = allVouchers.length
      ? table(
          h("tr", null, thl("凭证号"), th("守恒状态"), th("票面（元）"), th("分摊合计（元）"), th("差额（元）"), thl("异常码")),
          allVouchers.map((vc) => h("tr", null,
            tdl(vc.voucher_no),
            td(pill(vc.status, vc.status === "balanced" ? "p-g" : vc.status === "imbalanced" ? "p-r" : "p-o")),
            td(fmtCents(vc.voucher_amount_cents)), td(fmtCents(vc.allocated_total_cents)), td(fmtCents(vc.delta_cents)),
            tdl((vc.anomaly_codes || []).join(", ")))))
      : missBox("当前权限下无带凭证号的台账记录", "无凭证号记录不参与守恒校验，不视为已核平。");
    let dcEl = h("div", { class: "v2-note" }, "未填写毛利一（分），本次仅做凭据守恒校验。");
    if (d) {
      const dk = [
        ["期间", txt(d.period)],
        ["违规行数", txt(d.violation_count)],
        ["疑似双计（元）", fmtCents(d.suspected_double_count_cents)],
        ["raw 毛利二（元）", fmtCents(d.raw_gross_profit_two_cents)],
        ["safe 毛利二（元）", fmtCents(d.safe_gross_profit_two_cents)],
      ];
      const violations = d.violations || [];
      dcEl = frag(
        h("div", { class: "sec-title" }, "防双算审计 ", h("span", { class: "tag" }, d.empty_scope ? "本期无台账记录，不视为已核平" : "非共享台账")),
        kpiGrid(dk, "g5"),
        violations.length
          ? table(
              h("tr", null, thl("台账ID"), thl("对方"), thl("项目"), thl("规则码"), th("确认补偿（元）"), th("成本冲减（元）"), thl("说明")),
              violations.map((x) => h("tr", null,
                tdl(x.entry_id), tdl(x.counterparty), tdl(x.item_name), tdl(x.rule_code),
                td(fmtCents(x.confirmed_comp_cents)), td(fmtCents(x.cost_offset_cents)), tdl(x.detail))))
          : missBox("未发现补贴重复抵扣", "safe 毛利二与 raw 毛利二一致。"));
    }
    return frag(
      h("div", { class: "sec-title" }, "凭据守恒 ", h("span", { class: "tag" }, `会话角色 ${txt(v.session_role)}`)),
      kpiGrid(kpis, "g5"), tableEl, dcEl, disclosuresHtml([...(v.disclosures || []), ...(d ? d.disclosures || [] : [])]));
  }

  function renderRoi(r) {
    const hs = String(r.health_status || "");
    const label = ({
      not_computable_missing_scope: "未限定范围，仅供对照",
      not_computable_missing_campaign_fees: "活动未绑定自担费用",
      not_computable_unverified_fees: "费用凭证待核",
      not_computable_nonpositive_net_investment: "无正向自费净投入",
      not_computable_missing_baseline: "缺少基期订单",
      not_computable_incomplete_coverage: "销售或售后覆盖待核",
      not_computable_review_not_due: "复盘截止日未到",
      not_computable_missing_cost: "成本待核",
      not_computable_empty_window: "窗口无有效订单",
      not_computable_post_review_reversal: "存在跨期红冲",
      not_computable_overlapping_baseline: "基期与观察期重叠",
      unconfigured_threshold: "未设健康线",
      healthy: "达到健康线",
      below_health_line: "低于健康线",
    })[hs] || hs;
    const hsCls = hs === "healthy" ? "p-g" : hs.startsWith("not_computable") ? "p-r" : "p-o";
    const kpis = [
      ["健康状态", pill(label, hsCls)],
      ["ROI", r.roi_pct == null ? "待核" : `${r.roi_pct}%`],
      ["自费净投入（元）", fmtCents(r.self_funded_net_investment_cents)],
      ["复盘期毛利增量（元）", fmtCents(r.review_uplift_gross_profit_cents)],
      ["复盘期净销售增量（元）", fmtCents(r.review_uplift_net_sales_cents)],
    ];
    const windows = [r.campaign, r.baseline, r.review].filter(Boolean);
    return frag(
      h("div", { class: "verdict" }, pill(label, hsCls),
        h("div", null, `活动 ${txt(r.campaign_id)} · T+${txt(r.t_plus_days)} · 季节系数 ${r.seasonal_factor_applied ? "已施加" : "未施加（恒不施加）"}`)),
      kpiGrid(kpis, "g5"),
      table(
        h("tr", null, thl("窗口"), thl("区间"), th("天数"), th("订单数"), th("净销售（元）"), th("毛利（元）"), th("缺成本行")),
        windows.map((w) => h("tr", null,
          tdl(w.label), tdl(`${txt(w.start_date)} ~ ${txt(w.end_date)}`), td(txt(w.days)), td(txt(w.order_count)),
          td(fmtCents(w.net_sales_cents)), td(fmtCents(w.gross_profit_cents)), td(txt(w.missing_cost_line_count))))),
      disclosuresHtml(r.disclosures));
  }

  function renderInversionWave2(r) {
    const kpis = [
      ["扫描非赠品行", txt(r.scanned_line_count)],
      ["L1 账面倒挂行", txt(r.l1_inverted_count)],
      ["L1 倒挂亏损（元）", fmtCents(r.l1_total_loss_cents)],
      ["缺成本停算行", txt(r.missing_cost_line_count)],
      ["超阈值需复核", txt(r.exceeds_threshold_count)],
    ];
    const items = r.items || [];
    const truncNote = r.truncated
      ? h("div", { class: "v2-note", style: { margin: "6px 0" } }, `当前展示按单行亏损额降序前 ${items.length} 条（全月共 ${r.l1_inverted_count} 条）；上方汇总与亏损合计均为全月全量口径。`)
      : null;
    const unitNote = h("div", { class: "v2-note", style: { marginBottom: "6px" } }, "口径说明：单单位行按单价与单位成本计；多单位换算行（如箱/瓶）按整行收入与 base_qty × unit_cost 总成本对齐核算。");
    const tbl = items.length
      ? table(
          h("tr", null, thl("单行引用"), thl("SKU"), th("售价/行收入(元)"), th("账面成本(元)"), th("L1差额(元)"), th("票面保本返利率"), th("超阈值")),
          items.map((x) => h("tr", null,
            tdl(x.ref_id), tdl(x.sku), td(fmtCents(x.sale_price_cents)), td(fmtCents(x.book_cost_cents)), td(fmtCents(x.l1_margin_cents)),
            td(fmtPct(x.breakeven_rebate_rate)), td(x.exceeds_review_threshold === true ? pill("需复核", "p-r") : "—"))))
      : missBox("本期未检出已证 L1 账面倒挂", "请结合缺成本停算行数与披露判断覆盖度。");
    return frag(kpiGrid(kpis, "g5"), truncNote, items.length ? unitNote : null, tbl, disclosuresHtml(r.disclosures));
  }

  function renderRebateTiers(r) {
    const list = r.ranked_results || [];
    function referenceRange(x) {
      if (x.status !== "pending_verification") return null;
      const endpoint = (c) => (c == null ? "未知" : `${fmtCents(c)} 元`);
      const span = (pair) => (Array.isArray(pair) ? pair.map(endpoint).join(" 至 ") : "未知");
      return h("div", { class: "v2-note" },
        `已入账商品净额 ${endpoint(x.known_sales_cents)}。保守至乐观参考区间`, h("br"),
        `净销 ${span(x.sales_range_cents)}`, h("br"),
        `返利 ${span(x.rebate_range_cents)}`);
    }
    const chartBox = list.length ? h("div", { class: "v2-chart-card" }, h("h4", null, "多品牌资金统筹排序：每万元占压资金换取返利（元，应计未到账）"), h("div", { id: "ch-rebate-rank", class: "v2-chart" })) : null;
    const rows = list.map((x) => h("tr", null,
      td(x.capital_efficiency_rank != null ? pill("#" + x.capital_efficiency_rank, "p-g") : "—"),
      tdl(h("b", null, x.brand),
        h("div", { class: "v2-note" }, txt(x.tier_mode), " · ",
          x.protocol_basis === "erp_net_sales" ? "净销仅参考" : x.reference_only ? "厂家口径仅参考" : txt(x.protocol_basis))),
      td(x.status === "pending_verification" ? pill("待核", "p-o") : x.status === "reference_only_sales_basis" ? pill("净销参考", "p-b") : pill(x.status, sevCls(x.status))),
      td(x.status === "pending_verification" ? "待核" : fmtCents(x.achieved_cents)),
      td(fmtCents(x.gap_cents)), td(fmtCents(x.rebate_delta_cents)),
      td(fmtCents(x.local_absorbable_cents), x.anti_stuffing_cap_breached ? " " : null, x.anti_stuffing_cap_breached ? pill("超防窜货上限", "p-r") : null),
      td(h("b", null, x.rebate_per_10k_capital != null ? x.rebate_per_10k_capital : "—")),
      tdl(txt(x.recommendation), referenceRange(x))));
    const tbl = list.length
      ? table(
          h("tr", null, th("统筹排序"), thl("品牌/口径"), th("状态"), th("协议口径金额(元)"), th("坎级缺口(元)"), th("新增应计返利(元)"), th("本区可消化上限(元)"), th("每万元换返利(元)"), thl("三本账结论")),
          rows)
      : missBox("未提交有效协议");
    const detailBlocks = list.map((x) => {
      const cands = x.eligible_candidates || [];
      const excls = x.excluded_skus || [];
      const discs = x.disclosures || [];
      const candEl = cands.length
        ? h("div", { class: "v2-note" }, `合规快周转候选（${cands.length} 个 SKU）：`,
            joinKids(cands.map((c) => `${txt(c.sku)} 建议 ${txt(c.recommended_qty)}（${fmtCents(c.recommended_amount_cents)} 元，预计周转 ${txt(c.projected_dos_days)} 天）`), "；"))
        : null;
      const exclEl = excls.length
        ? h("div", { class: "v2-note" }, `剔除不参评 SKU（${excls.length} 个）：`,
            joinKids(excls.map((e) => `${txt(e.sku)}（${txt(e.reason)}）`), "；"))
        : null;
      const discList = discs.length ? h("ul", null, discs.map((d) => h("li", null, txt(d)))) : null;
      return h("details", { class: "card v2-disc" },
        h("summary", null, `${txt(x.brand)}（${txt(x.protocol_basis)}）三本账明细与剔除披露（候选 ${cands.length} / 剔除 ${excls.length} / 披露 ${discs.length}）`),
        candEl, exclEl, discList);
    });
    return frag(chartBox, tbl, detailBlocks);
  }

  function drawRebateChart(r) {
    const list = (r && r.ranked_results) || [];
    if (!list.length) { disposeChart("rebate_rank"); return; }
    mountChart("rebate_rank", "ch-rebate-rank", {
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: (params) => {
          const p = Array.isArray(params) ? params[0] : params;
          if (!p) return "";
          const raw = p.data && typeof p.data === "object" ? p.data._raw : p.value;
          const valTxt = raw == null || raw === "" ? "—（不适用/停用）" : `${String(raw)} 元/万元资金`;
          return `${String(p.name || "")}\n每万元占压资金换取返利：${valTxt}`;
        },
      },
      grid: { left: 100, right: 24, top: 16, bottom: 28 },
      xAxis: { type: "value", name: "元/万元资金" },
      yAxis: { type: "category", data: list.map((x) => x.brand).reverse() },
      series: [{
        name: "每万元占压资金换取返利",
        type: "bar",
        data: list.map((x) => ({
          value: x.rebate_per_10k_capital != null ? Number(x.rebate_per_10k_capital) : null,
          _raw: x.rebate_per_10k_capital != null ? x.rebate_per_10k_capital : null,
          itemStyle: { color: x.status === "actionable" ? "#0f766e" : (x.anti_stuffing_cap_breached ? "#dc2626" : "#94a3b8") },
        })).reverse(),
      }],
    });
  }

  function renderShadowAcceptance(r) {
    const gates = r.gates || [];
    const rows = gates.map((g) => h("tr", null,
      tdl(h("b", null, g.title)), td(pill(g.status, sevCls(g.status))), tdl(g.observed), tdl(g.threshold), tdl(g.detail)));
    return frag(
      h("div", { class: "verdict" }, pill(r.overall_status, sevCls(r.overall_status)), h("div", null, `验收期间 ${txt(r.period)} · 严格五级状态口径（数据不足绝不假放行）`)),
      table(h("tr", null, thl("门禁项"), th("状态"), thl("实测值"), thl("放行标准"), thl("说明")), rows),
      disclosuresHtml(r.disclosures));
  }

  // ---- Tab 4: 安全带 + 主数据 + 临期清库（含 3 张离线 ECharts 5 图表） ----
  function renderSafety(r) {
    const alerts = r.alerts || [];
    const totalAlerts = r.total_alerts != null ? r.total_alerts : alerts.length;
    const invCounts = r.counts_by_invariant || {};
    const groups = {};
    alerts.forEach((a) => {
      const key = String(a.invariant_id || "").slice(0, 5);
      (groups[key] = groups[key] || []).push(a);
    });
    const totalForPrefix = (prefix) => {
      let sum = 0; let found = false;
      Object.entries(invCounts).forEach(([k, v]) => {
        if (k.startsWith(prefix)) { sum += Number(v) || 0; found = true; }
      });
      return found ? sum : (groups[prefix] || []).length;
    };
    const renderAlertRow = (a) => h("div", { class: "alert-item " + (a.severity === "critical" ? "danger" : "warn") },
      h("div", null,
        h("div", null, a.detail),
        a.missing_data_disclosure ? h("div", { class: "v2-note warn" }, `缺数据披露：${a.missing_data_disclosure}`) : null),
      h("div", { class: "v2-note" },
        a.amount_cents != null ? `${fmtCents(a.amount_cents)} 元` : null,
        a.billing_customer_id != null ? [h("br"), `结算主体 #${a.billing_customer_id}`] : null,
        (a.evidence_docs || []).length ? [h("br"), "凭据：", a.evidence_docs.join(", ")] : null));
    const cards = Object.keys(INVARIANTS).map((code) => {
      const list = groups[code] || [];
      const fullCnt = totalForPrefix(code);
      const crit = list.filter((a) => a.severity === "critical").length;
      const countLabel = fullCnt > list.length ? `全量命中 ${fullCnt} 条（展示前 ${list.length} 条）` : (list.length ? `命中 ${list.length} 条（critical ${crit}）` : "本次 0 命中");
      const head = h("div", { class: "card-hd" }, h("h3", null, `${code} ${INVARIANTS[code]}`), h("small", null, countLabel));
      let items = fullCnt > 0
        ? h("div", { class: "v2-note" }, `全量命中 ${fullCnt} 条（不在当前展示窗口内，可切换上方筛选查看）`)
        : h("div", { class: "v2-note" }, "本次 0 命中（不视为平安，请结合披露判断）");
      if (list.length) {
        const restEl = list.length > 20
          ? h("details", { class: "v2-disc" }, h("summary", null, `展开本页其余 ${list.length - 20} 条告警`), h("div", { class: "alert-list" }, list.slice(20).map(renderAlertRow)))
          : null;
        items = frag(h("div", { class: "alert-list" }, list.slice(0, 20).map(renderAlertRow)), restEl);
      }
      return h("div", { class: "card" }, head, items);
    });
    const truncNote = r.truncated
      ? h("div", { class: "v2-note", style: { marginBottom: "8px" } }, `当前展示前 ${alerts.length} 条（筛选命中 ${r.matching_alerts} 条，全量 ${totalAlerts} 条）。`)
      : null;
    return frag(
      h("div", { class: "sec-title" }, "资金安全带 ", h("span", { class: "tag" }, `截至 ${txt(r.as_of_date)} · 全量命中 ${txt(totalAlerts)} 条 · 不可关闭`)),
      h("div", { class: "v2-chart-grid" },
        h("div", { class: "v2-chart-card" }, h("h4", null, "6 项不可降级安全带全量分布（条）"), h("div", { id: "ch-sf-bar", class: "v2-chart" })),
        h("div", { class: "v2-chart-card" }, h("h4", null, "临期分级与残次仓隔离分布（批）"), h("div", { id: "ch-exp-bar", class: "v2-chart" }))),
      truncNote, h("div", { class: "grid g3" }, cards), disclosuresHtml(r.disclosures));
  }

  function renderExpiry(r) {
    const batches = r.sellable_near_expiry || [];
    const damaged = r.damaged_isolated_batches || [];
    const kpis = [
      ["可售临期批次", txt(r.total_sellable_batches != null ? r.total_sellable_batches : batches.length)],
      ["残次仓隔离批次", String(damaged.length)],
      ["已证账面货值(元)", fmtCents(r.total_known_book_cost_cents)],
      ["预计现金回收(元)", r.total_estimated_recovery_cents == null ? "锁定/隐藏" : fmtCents(r.total_estimated_recovery_cents)],
      ["缺效期/缺成本批次", `${txt(r.missing_expiry_batch_count)} / ${txt(r.missing_cost_batch_count)}`],
    ];
    const truncNote = r.truncated
      ? h("div", { class: "v2-note", style: { margin: "6px 0" } }, `当前展示前 ${batches.length} 批（筛选命中 ${r.matching_batches} 批，全量可售临期 ${r.total_sellable_batches} 批）。`)
      : null;
    const rows = batches.map((b) => {
      const pcStatus = (b.policy_compliance && b.policy_compliance.policy_status) || "policy_unconfirmed";
      return h("tr", null,
        td(pill(TIER_LABELS[b.tier] || b.tier, sevCls(b.tier))),
        tdl(h("b", null, b.sku), h("div", { class: "v2-note" }, `${txt(b.warehouse_name)} · ${txt(b.product_name)}`)),
        td(b.expiry_date, h("div", { class: "v2-note" }, `剩 ${txt(b.remaining_days)} 天`, b.remaining_ratio != null ? ` (${fmtPct(b.remaining_ratio)})` : null)),
        td(b.on_hand), td(fmtCents(b.book_cost_cents)),
        td(b.recovery_estimation_locked ? pill("回收测算锁定", "p-n") : fmtCents(b.estimated_recovery_cents)),
        td(pill(pcStatus === "policy_verified" ? "政策已核" : "需确认品牌临期政策", sevCls(pcStatus))),
        tdl((b.suggested_actions || []).join("；")));
    });
    const tbl = rows.length
      ? table(
          h("tr", null, th("分档"), thl("仓库/SKU"), th("效期与剩余"), th("库存量"), th("账面货值(元)"), th("预计回收(元)"), th("品牌合规"), thl("处置建议")),
          rows)
      : missBox("当前筛选下无可售临期批次", "请结合残次仓隔离批次与缺效期披露核验完整度。");
    const dmgEl = damaged.length
      ? h("details", { class: "card v2-disc" },
          h("summary", null, `残次仓物理隔离批次（${damaged.length} 批，严禁混入可售清库池）`),
          table(
            h("tr", null, thl("仓库/SKU"), th("效期与剩余"), th("库存量"), th("账面货值(元)"), thl("处置说明")),
            damaged.map((b) => h("tr", null,
              tdl(h("b", null, b.sku), h("div", { class: "v2-note" }, `${txt(b.warehouse_name)} · ${txt(b.product_name)}`)),
              td(b.expiry_date, h("div", { class: "v2-note" }, `剩 ${txt(b.remaining_days)} 天`)),
              td(b.on_hand), td(fmtCents(b.book_cost_cents)), tdl((b.suggested_actions || []).join("；"))))))
      : null;
    return frag(
      h("div", { class: "sec-title v2-sub" }, "临期分级与清库回收测算 ", h("span", { class: "tag" }, "剩余保质期占比为主 + 绝对天数三档为辅 · 残次仓物理隔离")),
      kpiGrid(kpis, "g5"), truncNote, tbl, dmgEl, disclosuresHtml(r.disclosures));
  }

  function renderDirty(r) {
    const ranked = r.todo_ranked || [];
    const totalFindings = r.total_findings != null ? r.total_findings : (r.findings || []).length;
    const counts = r.counts_by_check || {};
    const countEntries = Object.entries(counts);
    const chipEl = countEntries.length
      ? h("div", { class: "v2-note", style: { margin: "6px 0 10px" } }, joinKids(countEntries.map(([k, v]) => pill(`${k}: ${v}`, "p-n")), " "))
      : null;
    const truncNote = r.truncated
      ? h("div", { class: "v2-note", style: { marginBottom: "8px" } }, `当前展示前 ${ranked.length} 条（筛选命中 ${r.matching_findings} 条，全量 ${totalFindings} 条）。`)
      : null;
    const kpis = [
      ["阻断级（BLOCKING）", txt(r.blocking_count)],
      ["全量发现数", txt(totalFindings)],
      ["数据完整", r.data_complete ? "是" : pill("否", "p-o")],
      ["未确认检查", txt((r.unconfirmed_checks || []).length)],
    ];
    const chartBox = countEntries.length ? h("div", { class: "v2-chart-card" }, h("h4", null, "主数据 8 类高频脏点全量分布（条）"), h("div", { id: "ch-md-bar", class: "v2-chart" })) : null;
    const emptyBox = totalFindings > 0
      ? missBox("当前筛选条件下无命中脏点", `全量共发现 ${totalFindings} 条主数据脏点，请切换上方「主数据检查项筛选」查看其他类别。`)
      : missBox("未发现主数据脏点", "请结合下方披露与「数据完整」判断结论是否可信。");
    const tableEl = ranked.length
      ? table(
          h("tr", null, thl("优先级"), th("级别"), thl("检查项"), thl("实体"), thl("问题"), th("涉及金额（元）"), thl("建议动作")),
          ranked.map((f, i) => h("tr", null,
            tdl(String(i + 1)), td(pill(f.severity, sevCls(f.severity))), tdl(f.check_id),
            tdl(f.entity_type, h("div", { class: "v2-note" }, f.entity_key)),
            tdl(f.detail), td(fmtCents(f.affected_amount_cents)), tdl(f.remediation_action))))
      : emptyBox;
    return frag(
      h("div", { class: "sec-title v2-sub" }, "主数据体检 ", h("span", { class: "tag" }, "8 类脏点 · 按价值排序待办")),
      kpiGrid(kpis), chartBox, chipEl, truncNote, tableEl, disclosuresHtml(r.disclosures));
  }

  function drawHealthCharts(sfVal, expVal, mdVal) {
    if (sfVal) {
      const invC = sfVal.counts_by_invariant || {};
      const codes = Object.keys(INVARIANTS);
      const vals = codes.map((c) => {
        let sum = 0;
        Object.entries(invC).forEach(([k, v]) => { if (k.startsWith(c)) sum += Number(v) || 0; });
        return sum;
      });
      mountChart("sf_bar", "ch-sf-bar", {
        tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
        grid: { left: 48, right: 16, top: 20, bottom: 32 },
        xAxis: { type: "category", data: codes },
        yAxis: { type: "value" },
        series: [{ name: "命中条数", type: "bar", barMaxWidth: 38, itemStyle: { color: "#dc2626" }, data: vals }],
      });
    }
    if (expVal) {
      const tc = expVal.tier_counts || {};
      const keys = Object.keys(TIER_LABELS);
      mountChart("exp_bar", "ch-exp-bar", {
        tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
        grid: { left: 48, right: 16, top: 20, bottom: 44 },
        xAxis: { type: "category", data: keys.map((k) => TIER_LABELS[k]), axisLabel: { interval: 0, rotate: 14 } },
        yAxis: { type: "value" },
        series: [{
          name: "批次数",
          type: "bar",
          barMaxWidth: 34,
          data: keys.map((k) => ({
            value: Number(tc[k] || 0),
            itemStyle: { color: k === "expired" ? "#b91c1c" : k === "damaged_isolated" ? "#64748b" : k === "ratio_breach" || k === "tier_30d" ? "#ea580c" : "#2563eb" },
          })),
        }],
      });
    }
    if (mdVal && mdVal.counts_by_check && Object.keys(mdVal.counts_by_check).length) {
      const entries = Object.entries(mdVal.counts_by_check);
      mountChart("md_bar", "ch-md-bar", {
        tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
        grid: { left: 190, right: 20, top: 14, bottom: 26 },
        xAxis: { type: "value" },
        yAxis: { type: "category", data: entries.map(([k]) => k).reverse() },
        series: [{ name: "脏点数", type: "bar", itemStyle: { color: "#d97706" }, data: entries.map(([, v]) => Number(v)).reverse() }],
      });
    }
  }

  // ---- Tab 5: 历史账套 What-If 只读试算沙盘 ----
  function renderSandbox(r) {
    const ok = r.computable === true;
    const kpis = [
      ["试算状态", pill(r.status, sevCls(r.status))],
      ["Verifier 2.0", pill(r.verifier_ok ? "PASS（已验试算标识与全数字）" : "FAIL", r.verifier_ok ? "p-g" : "p-r")],
      ["基期净销售（元）", fmtCents(r.baseline_sales_cents)],
      ["基期毛利（元）", fmtCents(r.baseline_gross_margin_cents)],
    ];
    const scs = r.scenarios || [];
    const chartBox = ok && scs.length
      ? h("div", { class: "v2-chart-card" }, h("h4", null, "三档情景敏感度矩阵：净销售与净毛利对比（元）"), h("div", { id: "ch-sb-matrix", class: "v2-chart" }))
      : null;
    const tbl = scs.length
      ? table(
          h("tr", null, thl("情景"), th("销量弹性"), th("试算净销售(元)"), th("试算主品成本(元)"), th("买赠成本(元)"), th("额外促销(元)"), th("提成变动(元)"), th("试算净毛利(元)"), th("较基期毛利变动(元)"), th("试算毛利率")),
          scs.map((s) => h("tr", null,
            tdl(h("b", null, s.scenario_label)),
            td(`${(Number(s.volume_change_bps) / 100).toFixed(1)}%`),
            td(fmtCents(s.simulated_sales_cents)), td(fmtCents(s.simulated_cost_cents)), td(fmtCents(s.simulated_gift_cost_cents)),
            td(fmtCents(s.simulated_extra_promo_fee_cents)), td(fmtCents(s.simulated_commission_delta_cents)),
            td(h("b", null, fmtCents(s.simulated_net_margin_cents))), td(fmtCents(s.delta_margin_vs_baseline_cents)), td(fmtPct(s.simulated_margin_rate)))))
      : null;
    const banner = r.simulation_banner || "[沙盘试算｜未生效｜未写回系统]";
    const rawSummary = String(r.summary_text || "");
    const cleanSummary = rawSummary.startsWith(banner) ? rawSummary.slice(banner.length).trim() : rawSummary;
    return frag(
      h("div", { class: "verdict" }, pill(banner, "p-o"), h("div", null, cleanSummary)),
      kpiGrid(kpis), chartBox, tbl, disclosuresHtml(r.disclosures));
  }

  function drawSandboxChart(r) {
    const scs = (r && r.scenarios) || [];
    if (!r || !r.computable || !scs.length) { disposeChart("sb_matrix"); return; }
    const labels = ["历史基期", ...scs.map((s) => `${s.scenario_label}(${(s.volume_change_bps / 100).toFixed(0)}%)`)];
    const salesData = [Number(r.baseline_sales_cents) / 100, ...scs.map((s) => Number(s.simulated_sales_cents) / 100)];
    const marginData = [Number(r.baseline_gross_margin_cents) / 100, ...scs.map((s) => Number(s.simulated_net_margin_cents) / 100)];
    mountChart("sb_matrix", "ch-sb-matrix", {
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      legend: { top: 0 },
      grid: { left: 56, right: 16, top: 32, bottom: 28 },
      xAxis: { type: "category", data: labels },
      yAxis: { type: "value", name: "元" },
      series: [
        { name: "净销售额(元)", type: "bar", itemStyle: { color: "#3b82f6" }, data: salesData.map((v) => Number(v.toFixed(2))) },
        { name: "净毛利(元)", type: "bar", itemStyle: { color: "#0f766e" }, data: marginData.map((v) => Number(v.toFixed(2))) },
      ],
    });
  }

  // ---- Tab 6: 生效参数与 Config Lint 预演 ----
  function renderConfig(cfg) {
    const head = h("div", { class: "verdict" },
      pill(cfg.configured ? "V2.0 参数锁已生效" : "沿用 V1.2 默认口径", cfg.configured ? "p-b" : "p-n"),
      h("div", null, `当前岗位：${txt(cfg.role)}`, cfg.config_hash ? ` · 配置指纹：${String(cfg.config_hash).slice(0, 16)}` : ""));
    return frag(head, h("pre", { class: "v2-pre" }, cfg.markdown));
  }

  let configReqSeq = 0;

  async function loadConfig() {
    const body = $("cfg-body");
    const mySeq = ++configReqSeq;
    try {
      const cfg = await get("/api/v2/config/explanation");
      if (mySeq !== configReqSeq) return;
      body.className = "";
      body.replaceChildren(renderConfig(cfg));
    } catch (err) {
      if (mySeq !== configReqSeq) return;
      if (redirectToLoginIfUnauth(err)) return;
      body.className = "";
      body.replaceChildren(missBox("解释单读取受限", errMsg(err)));
    }
  }

  let waterfallReqSeq = 0;

  async function loadWaterfall() {
    const body = $("wf-body");
    const mySeq = ++waterfallReqSeq;
    body.className = "loading-box"; body.textContent = "正在计算三因子毛利瀑布…";
    try {
      const r = await get("/api/v2/gross-margin-waterfall", {
        baseline_period: $("wf-base").value,
        current_period: $("wf-curr").value,
        split_dimension: $("wf-dim").value,
      });
      if (mySeq !== waterfallReqSeq) return;
      body.className = ""; body.replaceChildren(renderWaterfall(r));
      drawWaterfallCharts(r);
    } catch (err) {
      if (mySeq !== waterfallReqSeq) return;
      if (redirectToLoginIfUnauth(err)) return;
      body.className = ""; body.replaceChildren(missBox("毛利瀑布读取受限", errMsg(err)));
    }
  }

  let voucherAuditReqSeq = 0;

  async function loadVoucherAudit() {
    const body = $("va-body");
    const mySeq = ++voucherAuditReqSeq;
    body.className = "loading-box"; body.textContent = "正在审计…";
    try {
      const r = await get("/api/v2/finance/voucher-audit", {
        period: $("va-period").value,
        gross_profit_one_cents: $("va-gp1").value,
        voucher_no: $("va-voucher").value.trim(),
      });
      if (mySeq !== voucherAuditReqSeq) return;
      body.className = ""; body.replaceChildren(renderVoucherAudit(r));
    } catch (err) {
      if (mySeq !== voucherAuditReqSeq) return;
      if (redirectToLoginIfUnauth(err)) return;
      body.className = ""; body.replaceChildren(missBox("审计读取受限", errMsg(err)));
    }
  }

  let roiReqSeq = 0;

  async function loadRoi() {
    const body = $("roi-body");
    const mySeq = ++roiReqSeq;
    body.className = "loading-box"; body.textContent = "正在评估…";
    try {
      const params = new URLSearchParams({
        campaign_id: $("roi-cid").value.trim(),
        campaign_period: $("roi-camp").value,
        baseline_period: $("roi-base").value,
        t_plus_days: $("roi-tn").value,
      });
      for (const [field, param] of [["roi-products", "product_ids"], ["roi-customers", "customer_ids"]]) {
        const ids = $(field).value.trim();
        if (!ids) continue;
        for (const id of ids.split(/[,，\s]+/)) {
          if (!/^[1-9]\d*$/.test(id)) throw new Error("商品和客户 ID 需为正整数，多个用逗号分隔。");
          params.append(param, id);
        }
      }
      const r = await get("/api/v2/finance/self-funded-roi?" + params.toString());
      if (mySeq !== roiReqSeq) return;
      body.className = ""; body.replaceChildren(renderRoi(r));
    } catch (err) {
      if (mySeq !== roiReqSeq) return;
      if (redirectToLoginIfUnauth(err)) return;
      body.className = ""; body.replaceChildren(missBox("ROI 评估受限", errMsg(err)));
    }
  }

  let inversionReqSeq = 0;

  async function loadInversionWave2() {
    const body = $("inv2-body");
    const mySeq = ++inversionReqSeq;
    body.className = "loading-box"; body.textContent = "正在扫描三级倒挂…";
    try {
      const r = await get("/api/v2/finance/inversion-wave2", {
        period: $("inv2-period").value,
        review_threshold: $("inv2-thresh").value.trim(),
      });
      if (mySeq !== inversionReqSeq) return;
      body.className = ""; body.replaceChildren(renderInversionWave2(r));
    } catch (err) {
      if (mySeq !== inversionReqSeq) return;
      if (redirectToLoginIfUnauth(err)) return;
      body.className = ""; body.replaceChildren(missBox("倒挂扫描受限", errMsg(err)));
    }
  }

  let rebateReqSeq = 0;

  async function loadRebateTiers() {
    const body = $("rt-body");
    const mySeq = ++rebateReqSeq;
    body.className = "loading-box"; body.textContent = "正在测算三本账…";
    try {
      const protocols = JSON.parse($("rt-json").value);
      const r = await post("/api/v2/finance/rebate-tiers/evaluate", {
        as_of_date: $("rt-asof").value || null,
        protocols,
      });
      if (mySeq !== rebateReqSeq) return;
      body.className = ""; body.replaceChildren(renderRebateTiers(r));
      drawRebateChart(r);
    } catch (err) {
      if (mySeq !== rebateReqSeq) return;
      if (redirectToLoginIfUnauth(err)) return;
      body.className = ""; body.replaceChildren(missBox("返利三本账测算失败", errMsg(err)));
    }
  }

  let shadowReqSeq = 0;

  async function loadShadowAcceptance() {
    const body = $("sh-body");
    const mySeq = ++shadowReqSeq;
    body.className = "loading-box"; body.textContent = "正在汇总五门禁验收…";
    try {
      const r = await get("/api/v2/shadow-acceptance", { period: $("sh-period").value });
      if (mySeq !== shadowReqSeq) return;
      body.className = ""; body.replaceChildren(renderShadowAcceptance(r));
    } catch (err) {
      if (mySeq !== shadowReqSeq) return;
      if (redirectToLoginIfUnauth(err)) return;
      body.className = ""; body.replaceChildren(missBox("验收报告读取受限", errMsg(err)));
    }
  }

  let healthReqSeq = 0;

  async function loadHealth() {
    const sf = $("sf-body"), exp = $("exp-body"), md = $("md-body");
    const mySeq = ++healthReqSeq;
    sf.className = "loading-box"; sf.textContent = "正在运行资金安全带、临期清库与主数据体检…";
    clearEl(exp); clearEl(md);
    const [sfRes, expRes, mdRes] = await Promise.allSettled([
      get("/api/v2/health/safety-floor", { as_of_date: $("hf-asof").value, limit: $("hf-limit").value, invariant_id: $("hf-inv").value }),
      get("/api/v2/health/expiry-clearance", { as_of_date: $("hf-asof").value, limit: $("hf-limit").value, tier: $("hf-tier").value }),
      get("/api/v2/health/master-dirty", { as_of_date: $("hf-asof").value, limit: $("hf-limit").value, check_id: $("hf-check").value }),
    ]);
    if (mySeq !== healthReqSeq) return;
    const safeRender = (el, res, fn, title) => {
      if (res.status !== "fulfilled") {
        if (redirectToLoginIfUnauth(res.reason)) return false;
        el.replaceChildren(missBox(`${title}读取受限`, errMsg(res.reason)));
        return false;
      }
      try {
        el.replaceChildren(fn(res.value));
        return true;
      } catch (err) {
        el.replaceChildren(missBox(`${title}渲染异常`, errMsg(err)));
        return false;
      }
    };
    sf.className = "";
    const sfOk = safeRender(sf, sfRes, renderSafety, "资金安全带");
    const expOk = safeRender(exp, expRes, renderExpiry, "临期清库");
    const mdOk = safeRender(md, mdRes, renderDirty, "主数据体检");
    drawHealthCharts(sfOk ? sfRes.value : null, expOk ? expRes.value : null, mdOk ? mdRes.value : null);
  }

  let sandboxReqSeq = 0;

  async function loadSandbox() {
    const body = $("sb-body");
    const mySeq = ++sandboxReqSeq;
    body.className = "loading-box"; body.textContent = "正在开启只读事务执行三档情景试算…";
    try {
      const r = await post("/api/v2/sandbox/whatif", {
        period: $("sb-period").value,
        brand_or_category: $("sb-cat").value.trim() || null,
        price_change_bps: Number($("sb-price").value || 0),
        free_gift_ratio: $("sb-gift").value.trim() || "0",
        extra_promo_fee_cents: Number($("sb-promo").value || 0),
        commission_delta_bps: Number($("sb-comm").value || 0),
      });
      if (mySeq !== sandboxReqSeq) return;
      body.className = ""; body.replaceChildren(renderSandbox(r));
      drawSandboxChart(r);
    } catch (err) {
      if (mySeq !== sandboxReqSeq) return;
      if (redirectToLoginIfUnauth(err)) return;
      body.className = ""; body.replaceChildren(missBox("历史沙盘试算受限", errMsg(err)));
    }
  }

  async function runLintPreview() {
    const body = $("lint-body");
    body.className = "loading-box"; body.textContent = "正在执行 8 条 Config Lint 预演…";
    try {
      const candidates = JSON.parse($("lint-json").value);
      const splitCsv = (v) => String(v || "").split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
      const r = await post("/api/v2/config/lint-preview", {
        candidates,
        available_evidence_refs: splitCsv($("lint-ev").value),
        allowed_signoff_owners: splitCsv($("lint-own").value),
      });
      body.className = "";
      const discItems = Array.isArray(r.disclosures)
        ? r.disclosures
        : (r.disclosure ? [r.disclosure] : []);
      const selfAttestBanner = r.self_attested_preview_only
        ? h("div", { class: "v2-note" }, `自声明预演提示：${discItems.join("；") || "仅用于只读预演，不代表已核签或已写盘生效。"}`)
        : disclosuresHtml(discItems);
      if (r.valid) {
        body.replaceChildren(
          h("div", { class: "verdict" }, pill("PASS（只读预演通过，未写盘）", "p-g"), h("div", null, `配置指纹：${String(r.config_hash || "").slice(0, 16)}`)),
          selfAttestBanner,
          h("pre", { class: "v2-pre" }, r.explanation_markdown));
      } else {
        const violations = r.violations || [];
        body.replaceChildren(
          h("div", { class: "verdict" }, pill("BLOCKED（命中 Config Lint 阻断规则）", "p-r"), h("div", null, `共 ${violations.length} 条违规，已阻止编译`)),
          selfAttestBanner,
          table(
            h("tr", null, thl("规则"), thl("参数键"), thl("阻断原因")),
            violations.map((v) => h("tr", null, tdl(pill(v.rule_id, "p-r")), tdl(v.key), tdl(v.message)))));
      }
    } catch (err) {
      if (redirectToLoginIfUnauth(err)) return;
      body.className = ""; body.replaceChildren(missBox("预演请求失败", errMsg(err)));
    }
  }

  // 修复：导航切换事件直接绑定在 #v2-nav（位于 header 内，不在 main 内）
  nav.addEventListener("click", (e) => {
    const tab = e.target.closest("[data-tab]");
    if (tab && !tab.disabled) {
      clearMsg();
      activate(tab.dataset.tab);
    }
  });

  main.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    if (demoMode) {
      showMsg("演示模式为只读视角，禁止写入或变更行动状态。", "err");
      return;
    }
    const act = btn.dataset.act;
    const id = btn.dataset.id;
    const effAsOf = state.todayAsOf || ($("today-asof") ? $("today-asof").value : "") || null;
    btn.disabled = true;
    try {
      if (act === "ack") {
        await post(`/api/v2/actions/${encodeURIComponent(id)}/ack`, { as_of_date: effAsOf });
        showMsg(`行动 #${id} 已确认接手。`, "ok");
        await loadToday();
      } else if (act === "ignore") {
        const box = btn.closest(".v2-actions");
        const input = box ? box.querySelector(".v2-reason") : null;
        const reason = input ? input.value.trim() : "";
        if (reason.length < 4) { showMsg("忽略必须填写原因（至少 4 个字符）。", "err"); return; }
        await post(`/api/v2/actions/${encodeURIComponent(id)}/ignore`, {
          reason,
          as_of_date: effAsOf,
        });
        showMsg(`行动 #${id} 已忽略。`, "ok");
        await loadToday();
      } else if (act === "create") {
        const box = btn.closest(".v2-actions");
        const payload = {
          signal_id: Number(id),
          card_id: box.dataset.card,
          selected_option: box.querySelector(".v2-opt").value,
          owner_user_id: box.querySelector(".v2-owner").value.trim(),
          due_date: box.querySelector(".v2-due").value,
          as_of_date: effAsOf,
        };
        if (!payload.owner_user_id || !payload.due_date) { showMsg("请填写责任人与截止日期。", "err"); return; }
        const rec = await post("/api/v2/actions", payload);
        const createdId = rec && rec.action_id != null ? rec.action_id : "";
        showMsg(`已按策略卡创建行动 #${createdId}。`, "ok");
        await loadToday();
      } else if (act === "verify-close") {
        const box = btn.closest("[data-close-level]");
        const lvl = box.dataset.closeLevel;
        let evidence = {};
        if (lvl === "A_direct_erp_doc") {
          const docs = box.querySelector(".vc-docs").value.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
          const dtype = box.querySelector(".vc-dtype").value.trim();
          const vdate = box.querySelector(".vc-vdate").value;
          if (!docs.length || !dtype || !vdate) { showMsg("A 级核验必须填写 ERP 单号、单据类型与核验日期。", "err"); return; }
          evidence = { erp_doc_nos: docs, doc_type: dtype, verified_at: vdate };
        } else if (lvl === "B_indirect_observation") {
          const mkey = box.querySelector(".vc-mkey").value.trim();
          const days = Number(box.querySelector(".vc-days").value);
          if (!mkey || !(days >= 1 && days <= 90)) { showMsg("B 级观察必须选择注册指标键并填写 1~90 天观察窗。", "err"); return; }
          evidence = { metric_key: mkey, observation_window_days: days };
        } else {
          const sum = box.querySelector(".vc-sum").value.trim();
          if (sum.length < 4) { showMsg("C 级本人回报摘要至少 4 个字符。", "err"); return; }
          evidence = { report_summary: sum, reported_by: state.userId || "" };
        }
        await post(`/api/v2/actions/${encodeURIComponent(id)}/verify-close`, {
          evidence,
          as_of_date: effAsOf,
        });
        showMsg(`行动 #${id} 已通过 ${lvl} 核验并结案。`, "ok");
        await loadToday();
      }
    } catch (err) {
      if (redirectToLoginIfUnauth(err)) return;
      showMsg(errMsg(err), "err");
    } finally {
      btn.disabled = false;
    }
  });

  $("btn-today").addEventListener("click", () => { clearMsg(); loadToday(); });
  if ($("today-all")) $("today-all").addEventListener("change", () => { clearMsg(); loadToday(); });
  $("btn-wf").addEventListener("click", () => { clearMsg(); loadWaterfall(); });
  $("btn-va").addEventListener("click", () => { clearMsg(); loadVoucherAudit(); });
  if ($("roi-claim")) $("roi-claim").hidden = demoMode;
  if ($("roi-claim-form")) $("roi-claim-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const msg = $("roi-claim-status");
    const campaign = $("roi-cid").value.trim();
    const period = $("roi-camp").value;
    const amount = $("roi-advance").value;
    if (!campaign || !period || !/^\d+(?:\.\d{1,2})?$/.test(amount)) {
      msg.textContent = "请先填写活动 ID、活动期和垫付金额（最多两位小数）。";
      return;
    }
    const [yuan, fen = ""] = amount.split(".");
    try {
      const result = await post("/api/workbench/target-profit/fee-claims", {
        campaign_id: campaign,
        period,
        counterparty: $("roi-vendor").value.trim(),
        item_name: $("roi-item").value.trim(),
        advanced_cents: Number(yuan + fen.padEnd(2, "0")),
        create_only: true,
      });
      msg.textContent = `活动 ${campaign} 已登记台账 #${result.entry_id}，请重新评估 ROI。`;
      $("roi-claim-form").reset();
      $("roi-body").textContent = "";
    } catch (err) {
      if (!redirectToLoginIfUnauth(err)) msg.textContent = errMsg(err);
    }
  });
  $("btn-roi").addEventListener("click", () => { clearMsg(); loadRoi(); });
  $("btn-inv2").addEventListener("click", () => { clearMsg(); loadInversionWave2(); });
  $("btn-rt").addEventListener("click", () => { clearMsg(); loadRebateTiers(); });
  $("btn-sh").addEventListener("click", () => { clearMsg(); loadShadowAcceptance(); });
  $("btn-hf").addEventListener("click", () => { clearMsg(); loadHealth(); });
  $("btn-sb").addEventListener("click", () => { clearMsg(); loadSandbox(); });
  $("btn-lint").addEventListener("click", () => { clearMsg(); runLintPreview(); });

  async function init() {
    const setVal = (id, v) => { const el = $(id); if (el) el.value = v; };
    try {
      let defaultCurr = currMonth();
      let defaultBase = prevMonth();
      let defaultAsOf = todayIso();
      let defaultPeriodStart = `${defaultCurr}-01`;
      let defaultPeriodEnd = addIsoDays(defaultAsOf, 1);
      try {
        const boot = await get("/api/workbench/bootstrap");
        applyServerDemoMode(boot && boot.is_demo);
        if (boot && boot.filters && boot.filters.default_as_of_date) {
          defaultAsOf = String(boot.filters.default_as_of_date);
        }
        if (boot && boot.filters && boot.filters.default_period_start) {
          defaultPeriodStart = String(boot.filters.default_period_start);
        }
        if (boot && boot.filters && boot.filters.default_period_end) {
          defaultPeriodEnd = String(boot.filters.default_period_end);
        } else {
          defaultPeriodEnd = addIsoDays(defaultAsOf, 1);
        }
        const ms = (boot && boot.filters && Array.isArray(boot.filters.months))
          ? boot.filters.months
          : [];
        if (ms.length >= 2) {
          defaultCurr = ms[0];
          defaultBase = ms[1];
        } else if (ms.length === 1) {
          defaultCurr = ms[0];
        }
      } catch (_e) {
        // 保持自然月默认
      }
      state.defaultPeriodStart = defaultPeriodStart;
      state.defaultPeriodEnd = defaultPeriodEnd;
      state.defaultAsOf = defaultAsOf;
      state.filters = {
        period_start: defaultPeriodStart,
        period_end: defaultPeriodEnd,
        as_of_date: defaultAsOf,
        preset: "",
      };
      syncV2PeriodBarUI();
      const applyBtn = $("btn-v2-period-apply");
      if (applyBtn) {
        applyBtn.addEventListener("click", () => {
          applyV2GlobalDateRange(
            $("v2-period-start") ? $("v2-period-start").value : "",
            $("v2-period-end") ? $("v2-period-end").value : "",
            "",
          );
        });
      }
      document.querySelectorAll("[data-v2-preset]").forEach((btn) => {
        btn.addEventListener("click", () => {
          applyV2GlobalDateRange("", "", btn.getAttribute("data-v2-preset") || "default");
        });
      });
      if ($("hd-home")) $("hd-home").href = withDemo("/");
      if ($("hd-cockpit")) $("hd-cockpit").href = withDemo("/cockpit");
      if ($("roi-claim")) $("roi-claim").hidden = demoMode;
      setVal("wf-base", defaultBase);
      setVal("wf-curr", defaultCurr);
      setVal("va-period", defaultCurr);
      setVal("roi-camp", defaultCurr);
      setVal("roi-base", defaultBase);
      setVal("inv2-period", defaultCurr);
      setVal("sh-period", defaultCurr);
      setVal("sb-period", defaultCurr);
      setVal("today-asof", defaultAsOf);
      setVal("hf-asof", defaultAsOf);
      setVal("rt-asof", defaultAsOf);
      const cfg = await get("/api/v2/config/explanation");
      state.role = cfg.role;
      if ($("hd-identity")) {
        $("hd-identity").textContent = `岗位：${cfg.role}${demoMode ? "（演示模式，只读）" : ""}`;
      }
      if ($("cfg-body")) {
        $("cfg-body").className = "";
        $("cfg-body").replaceChildren(renderConfig(cfg));
      }
      if (["boss", "finance", "admin"].includes(cfg.role) && $("cfg-lint-card")) {
        $("cfg-lint-card").classList.remove("hidden");
      }
      const reqTabParam = new URLSearchParams(window.location.search).get("tab");
      const reqHashTab = window.location.hash ? window.location.hash.replace(/^#/, "") : "";
      const initialTab =
        reqTabParam && isTabAllowed(reqTabParam)
          ? reqTabParam
          : reqHashTab && isTabAllowed(reqHashTab)
            ? reqHashTab
            : "today";
      activate(initialTab);

      const closeV2Drawer = () => {
        const d = $("v2-drawer");
        if (!d) return;
        d.classList.add("hidden");
        d.setAttribute("aria-hidden", "true");
      };
      const openV2Drawer = (title, content) => {
        const d = $("v2-drawer");
        const t = $("v2-drawer-title");
        const b = $("v2-drawer-body");
        if (!d || !t || !b) return;
        t.textContent = title || "详情";
        mount(b, nodesFromHtml(content));
        d.classList.remove("hidden");
        d.setAttribute("aria-hidden", "false");
      };
      if ($("v2-drawer-close")) $("v2-drawer-close").addEventListener("click", closeV2Drawer);
      if ($("v2-drawer-bg")) $("v2-drawer-bg").addEventListener("click", closeV2Drawer);

      if (window.SMBAIAdvisor && typeof window.SMBAIAdvisor.init === "function") {
        window.SMBAIAdvisor.init({
          getRole: () => state.role || "boss",
          isDemo: () => Boolean(demoMode),
          getFilters: () => {
            const f = {};
            if (state.filters.preset) {
              f.preset = state.filters.preset;
            } else {
              if (state.filters.period_start) f.period_start = state.filters.period_start;
              if (state.filters.period_end) f.period_end = state.filters.period_end;
            }
            if (state.filters.as_of_date) f.as_of_date = state.filters.as_of_date;
            return f;
          },
          goTab: (tabId) => {
            if (tabId === "evolution" && isTabAllowed("evolution")) {
              activate("evolution");
              return;
            }
            if (tabId === "finance" && isTabAllowed("waterfall")) {
              activate("waterfall");
              return;
            }
            if (tabId === "expenses-roi" && isTabAllowed("finance")) {
              activate("finance");
              return;
            }
            if (
              (tabId === "data-ontology" || tabId === "alerts" || tabId === "procurement") &&
              isTabAllowed("health")
            ) {
              activate("health");
              return;
            }
            if (tabId === "today_actions" && isTabAllowed("today")) {
              activate("today");
              return;
            }
            window.location.assign(withDemo("/cockpit"));
          },
          openAttribution: () => {
            window.location.assign(withDemo("/cockpit"));
          },
          openReceipt: async (docRef) => {
            if (!docRef || !window.SMBAPI || typeof window.SMBAPI.openDetailLink !== "function") {
              return;
            }
            await window.SMBAPI.openDetailLink(docRef, "", openV2Drawer);
          },
          openErpGuide: () => {
            window.location.assign(withDemo("/cockpit"));
          },
        });
        get("/api/workbench/alerts")
          .then((al) => {
            const cnt = (al && al.summary && al.summary.active_count) || 0;
            if (window.SMBAIAdvisor && typeof window.SMBAIAdvisor.syncAlertBadge === "function") {
              window.SMBAIAdvisor.syncAlertBadge(cnt);
            }
          })
          .catch(() => {});
      }
    } catch (err) {
      if (!demoMode) {
        try {
          const stResp = await fetch("/api/auth/status", { credentials: "same-origin" });
          if (stResp.ok) {
            const st = await stResp.json();
            if (st && st.needs_setup) {
              window.location.replace("/setup");
              return;
            }
          }
        } catch (_stErr) {
          /* ignore and fall through */
        }
      }
      if (redirectToLoginIfUnauth(err)) return;
      state.role = null;
      renderNav();
      if ($("hd-identity")) $("hd-identity").textContent = "未登录或未就绪";
      showMsg(errMsg(err), "err");
      if (main) {
        main.replaceChildren(
          h("div", { class: "v2-card" },
            h("h3", null, "尚未登录或服务暂未就绪"),
            h("p", null, errMsg(err)),
            h("p", { style: { marginTop: "12px", display: "flex", gap: "10px", flexWrap: "wrap" } },
              h("a", { class: "btn-primary", href: "/login?next=/v2" }, "前往员工账号登录"),
              h("a", { class: "btn-ghost", href: "/setup" }, "首次开箱初始化"),
              h("a", { class: "btn-ghost", href: "/v2?demo=1" }, "查看演示数据"))));
      }
    }
  }

  init();
})();
