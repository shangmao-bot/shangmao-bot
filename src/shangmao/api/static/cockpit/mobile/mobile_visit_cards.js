/* 商贸Bot（啄客AI）手机端「顺路三卡」视图（WO-58）
 * 严格约束：100% 纯 DOM API（createElement / createElementNS / textContent），
 * 不拼接 HTML 字符串、不动态执行脚本、不写内联事件、不用系统 Emoji、不引外链。
 * 卡片载荷零底价、零毛利、零返利、零账龄，只读取路由归一化后的 `_ui` 字段。
 */
(function (global) {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const API = () => global.SMBAPI;
  const UI = () => global.SMBMobileUI;
  const VIEW_ID = "visit-cards";
  const TITLE = "顺路三卡";
  const ENTRY_TTL_MS = 60000;
  const KIND_TONES = { store_churn: "p-r", peer_gap: "p-b", routine_replenish: "p-n" };
  const READ_ONLY_TEXT = "只读访问令牌不可提交";
  const FALLBACK_ERROR_TEXT = "操作未完成，请稍后重试";
  const PLACEHOLDER_ERROR_RE = /^(?:null|undefined|\[object [^\]]*\]|\{\})$/i;
  const CJK_RE = /[\u3400-\u9fff\uf900-\ufaff]/;
  const FALLBACK_BASIS = "系统按同商圈门店与这家店自身的进货节奏判断，值得顺路看一眼。";
  const FALLBACK_PITCH = "进店先看货架和库存，再按店里的实际情况反馈。";
  const FEEDBACK_OPTIONS = [
    ["restock_now", "当场要补", "m-vc-fb-main"],
    ["stock_plenty", "余货还多", ""],
    ["bought_elsewhere", "从别处进", ""],
    ["switched_sku", "换品了", ""],
    ["skip_today", "今日顺路来不及，先跳过", "m-vc-fb-skip"],
  ];

  const state = {
    payload: null,
    customerId: "",
    ctx: null,
    main: null,
    inFlight: false,
    renderSeq: 0,
    done: {},
  };
  const entryCache = { expiresAt: 0, storeCount: 0, cardCount: 0 };
  // 总览入口请求代次：迟到的旧代次响应一律丢弃，只认最后一次调用
  let entryReqSeq = 0;

  function isDemo() {
    const boot = (state.ctx && state.ctx.boot) || {};
    return boot.is_demo === true;
  }

  function isReadOnlyToken(payload) {
    const boot = (state.ctx && state.ctx.boot) || {};
    if (boot.read_only_token === true) return true;
    // 服务端已判定不可提交且并非演示模式：只可能是只读访问令牌
    return payload != null && payload.can_submit_feedback === false && !isDemo();
  }

  function errorText(err) {
    // 异常兜底：空值、占位串或没有中文业务说明的一律回退固定文案，绝不直出 null / undefined
    let raw = "";
    if (typeof err === "string") raw = err;
    else if (err && typeof err.message === "string") raw = err.message;
    else if (err && typeof err.detail === "string") raw = err.detail;
    const text = String(raw || "").trim();
    if (!text || text.length > 200 || PLACEHOLDER_ERROR_RE.test(text)) return FALLBACK_ERROR_TEXT;
    return CJK_RE.test(text) ? text : FALLBACK_ERROR_TEXT;
  }

  function findByClass(node, cls) {
    if (!node) return null;
    if (node.classList && node.classList.contains(cls)) return node;
    const children = node.childNodes || [];
    for (let i = 0; i < children.length; i += 1) {
      const hit = findByClass(children[i], cls);
      if (hit) return hit;
    }
    return null;
  }

  function entryCountText(storeCount, cardCount) {
    return cardCount > 0 ? `${storeCount} 家店 · ${cardCount} 张卡待看` : "今天没有待跟进的三卡";
  }

  function cardsOf(store) {
    return (store && Array.isArray(store.cards) && store.cards) || [];
  }

  function currentStore(stores) {
    for (let i = 0; i < stores.length; i += 1) {
      if (String(stores[i].customer_id) === state.customerId) return stores[i];
    }
    return stores[0];
  }

  function doneKey(info) {
    return `${info.customer_id}|${info.product_id == null ? "" : info.product_id}|${info.card_kind}`;
  }

  function feedbackLabel(code) {
    const hit = FEEDBACK_OPTIONS.find((pair) => pair[0] === code);
    return hit ? hit[1] : code;
  }

  function loadStoreCards(customerId) {
    const params = customerId ? { customer_id: customerId } : {};
    return API().get("/api/workbench/distill-visit-cards", params);
  }

  // ── 纯矢量图标 ──
  function svgNode(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    Object.keys(attrs || {}).forEach((key) => {
      node.setAttribute(key, String(attrs[key]));
    });
    return node;
  }

  function makeIcon(kind) {
    const svg = svgNode("svg", {
      viewBox: "0 0 24 24",
      width: "18",
      height: "18",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "1.8",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      "aria-hidden": "true",
    });
    const shapes =
      kind === "chevron"
        ? [["polyline", { points: "9 6 15 12 9 18" }]]
        : [
            ["rect", { x: "4", y: "3", width: "16", height: "18", rx: "2" }],
            ["path", { d: "M8 8h8" }],
            ["path", { d: "M8 12h8" }],
            ["path", { d: "M8 16h5" }],
          ];
    shapes.forEach(([tag, attrs]) => {
      svg.appendChild(svgNode(tag, attrs));
    });
    return svg;
  }

  // ── 单张卡 ──
  function markDone(area, buttons, activeBtn, label) {
    buttons.forEach((btn) => {
      btn.disabled = true;
      btn.classList.remove("is-busy");
    });
    activeBtn.classList.add("is-done");
    const hint = UI().el("div", "m-vc-fb-hint", `已记录：${label}`);
    hint.dataset.doneHint = "1";
    area.appendChild(hint);
  }

  async function submitFeedback(info, code, label, activeBtn, area, buttons) {
    if (state.inFlight) return;
    const ui = UI();
    const customerId = info.customer_id;
    if (customerId == null) {
      ui.showToast("这张卡缺少门店信息，暂时无法反馈");
      return;
    }
    if (isReadOnlyToken(state.payload)) {
      ui.showToast(READ_ONLY_TEXT, 3200);
      return;
    }
    state.inFlight = true;
    buttons.forEach((btn) => {
      btn.disabled = true;
    });
    activeBtn.classList.add("is-busy");
    try {
      await API().post("/api/workbench/distill-visit-cards/feedback", {
        customer_id: customerId,
        product_id: info.product_id == null ? null : info.product_id,
        card_kind: info.card_kind || "routine_replenish",
        feedback_code: code,
        note: "",
      });
      state.done[doneKey(info)] = code;
      markDone(area, buttons, activeBtn, label);
      ui.showToast(`已记录：${label}`);
    } catch (err) {
      buttons.forEach((btn) => {
        btn.disabled = false;
      });
      activeBtn.classList.remove("is-busy");
      ui.showToast(`反馈未提交：${errorText(err)}`, 3200);
    } finally {
      state.inFlight = false;
    }
  }

  function buildFeedback(info) {
    const ui = UI();
    const area = ui.el("div", "m-vc-fb");
    area.setAttribute("role", "group");
    area.setAttribute("aria-label", "进店情况反馈");
    const grid = ui.el("div", "m-vc-fb-grid");
    const buttons = [];
    const skipButtons = [];
    const demo = isDemo();
    const readOnly = !demo && isReadOnlyToken(state.payload);
    FEEDBACK_OPTIONS.forEach(([code, label, cls]) => {
      const btn = ui.el("button", `m-vc-fb-btn${cls ? ` ${cls}` : ""}`, label);
      btn.type = "button";
      btn.dataset.feedbackCode = code;
      buttons.push(btn);
      if (demo) {
        btn.disabled = true;
        btn.title = "演示模式只读，正式环境可点选反馈";
      } else if (readOnly) {
        // 只读访问令牌：反馈按钮全部禁用，悬停即可看到原因
        btn.disabled = true;
        btn.title = READ_ONLY_TEXT;
      } else {
        btn.addEventListener("click", () => submitFeedback(info, code, label, btn, area, buttons));
      }
      if (code === "skip_today") skipButtons.push(btn);
      else grid.appendChild(btn);
    });
    area.appendChild(grid);
    skipButtons.forEach((btn) => area.appendChild(btn));
    if (demo) {
      area.appendChild(ui.el("div", "m-vc-fb-hint", "演示模式只读，正式环境可点选反馈"));
    } else if (readOnly) {
      area.appendChild(ui.el("div", "m-vc-fb-hint", READ_ONLY_TEXT));
    } else {
      const doneCode = state.done[doneKey(info)];
      if (doneCode) {
        const hit = buttons.find((btn) => btn.dataset.feedbackCode === doneCode) || buttons[0];
        markDone(area, buttons, hit, feedbackLabel(doneCode));
      }
    }
    return area;
  }

  function buildCard(card) {
    const ui = UI();
    const info = (card && card._ui) || {};
    const kind = KIND_TONES[info.card_kind] ? info.card_kind : "routine_replenish";
    const box = ui.el("section", "m-vc-card");
    box.setAttribute("aria-label", info.title || "跟进卡");

    const hd = ui.el("div", "m-vc-card-hd");
    hd.appendChild(ui.el("span", "m-vc-card-title", info.title || "跟进卡"));
    hd.appendChild(ui.el("span", `m-pill m-vc-kind ${KIND_TONES[kind]}`, info.kind_label || "提醒"));
    if (info.implicit_verified_28d === true) hd.appendChild(ui.el("span", "m-pill p-g", "28 天内有实单"));
    box.appendChild(hd);

    const basis = ui.el("div", "m-vc-basis");
    basis.appendChild(ui.el("span", "m-vc-lbl", "为什么是这家"));
    basis.appendChild(ui.el("div", "m-vc-basis-tx", info.basis_text || FALLBACK_BASIS));
    box.appendChild(basis);

    const pitch = ui.el("div", "m-vc-pitch");
    pitch.appendChild(ui.el("span", "m-vc-lbl", "进店直接这样开口"));
    pitch.appendChild(ui.el("div", "m-vc-pitch-tx", info.opening_pitch || FALLBACK_PITCH));
    box.appendChild(pitch);

    box.appendChild(buildFeedback(info));
    return box;
  }

  function buildStoreSelect(stores, store) {
    const ui = UI();
    const sel = document.createElement("select");
    sel.className = "m-vc-store-select";
    sel.setAttribute("aria-label", "切换门店");
    stores.forEach((item) => {
      const opt = document.createElement("option");
      opt.value = String(item.customer_id);
      opt.textContent = item.customer_name || "未命名门店";
      if (item === store) opt.selected = true;
      sel.appendChild(opt);
    });
    sel.addEventListener("change", () => {
      state.customerId = sel.value;
      paint();
    });
    return ui.makeCard("选择门店", { bodyNode: sel }).card;
  }

  function paint() {
    const ui = UI();
    const main = state.main;
    const payload = state.payload;
    if (!ui || !main || !payload) return;
    const frag = document.createDocumentFragment();
    const stores = Array.isArray(payload.stores) ? payload.stores : [];
    const cardTotal = Number(payload.card_count || 0);
    frag.appendChild(ui.makeSecTitle(TITLE, `${stores.length} 家店 · ${cardTotal} 张卡`));
    frag.appendChild(
      ui.makeVerdict(
        "一店三卡（整店异常已归并）",
        "每家店最多三张卡：进店前看一眼，出来按实际情况点一下，系统会据此校正后续提醒。",
      ),
    );
    // 只读访问令牌：三卡照常可看，但页面顶部与每张卡上都明确提示不可提交
    if (!isDemo() && isReadOnlyToken(payload)) {
      frag.appendChild(ui.el("div", "m-vc-fb-hint", READ_ONLY_TEXT));
    }
    if (!stores.length) {
      const av = payload.availability || {};
      frag.appendChild(
        ui.el("div", "m-empty", av.unlock_hint || "今天顺路没有需要特别跟进的门店，照常拜访即可。"),
      );
      main.replaceChildren(frag);
      return;
    }
    const store = currentStore(stores);
    if (stores.length > 1) frag.appendChild(buildStoreSelect(stores, store));
    frag.appendChild(ui.el("div", "m-vc-store-name", store.customer_name || "未命名门店"));
    const cards = cardsOf(store);
    cards.forEach((card) => frag.appendChild(buildCard(card)));
    if (!cards.length) frag.appendChild(ui.el("div", "m-empty", "这家店今天没有需要跟进的卡。"));
    main.replaceChildren(frag);
  }

  function buildErrorBox(err) {
    const ui = UI();
    const box = ui.el("div", "m-miss-box");
    box.appendChild(ui.el("h4", "", `无法加载「${TITLE}」`));
    box.appendChild(ui.el("p", "", errorText(err)));
    return box;
  }

  // ── 视图入口（由 mobile_app.js 在虚拟视图 visit-cards 调用）──
  async function renderView(main, ctx) {
    const ui = UI();
    state.ctx = ctx || {};
    state.main = main;
    state.customerId = "";
    const seq = ++state.renderSeq;
    // 用户已切到别的视角时，迟到的响应一律丢弃，绝不覆盖新视角
    const stale = () =>
      seq !== state.renderSeq ||
      state.main !== main ||
      !state.ctx ||
      state.ctx.activeView !== VIEW_ID;
    if (!ui || !main) return;
    main.replaceChildren(ui.el("div", "m-loading", "正在整理你顺路要看的门店三卡…"));
    try {
      const payload = await loadStoreCards("");
      if (stale()) return;
      state.payload = payload;
    } catch (err) {
      if (stale()) return;
      main.replaceChildren(buildErrorBox(err));
      return;
    }
    paint();
  }

  // ── 「更多」页宫格入口（全部岗位可见）──
  function decorateMoreHub(main, ctx) {
    const ui = UI();
    if (!ui || !main) return;
    const tile = ui.el("button", "m-more-tile m-vc-hub-tile");
    tile.type = "button";
    tile.dataset.moreTab = VIEW_ID;
    const top = ui.el("div", "m-more-tile-top");
    const ico = ui.el("span", "m-more-ico");
    ico.appendChild(makeIcon("cards"));
    top.appendChild(ico);
    top.appendChild(ui.makePill("已开通", "p-g"));
    tile.appendChild(top);
    tile.appendChild(ui.el("div", "m-more-name", TITLE));
    tile.appendChild(ui.el("div", "m-more-desc", "进店前看三张卡，出来点一下实际情况"));
    tile.addEventListener("click", () => {
      if (ctx && typeof ctx.goTab === "function") ctx.goTab(VIEW_ID);
    });
    const grid = typeof main.querySelector === "function" ? main.querySelector(".m-more-grid") : null;
    if (grid && typeof grid.insertBefore === "function" && grid.firstChild) {
      grid.insertBefore(tile, grid.firstChild);
    } else if (grid) {
      grid.appendChild(tile);
    } else if (typeof main.insertBefore === "function" && main.firstChild) {
      main.insertBefore(tile, main.firstChild);
    } else {
      main.appendChild(tile);
    }
  }

  // ── 业务员总览页顶部快捷入口（其余岗位从「更多」进入）──
  function buildEntryCard(ctx, storeCount, cardCount) {
    const ui = UI();
    const btn = ui.el("button", "m-vc-entry");
    btn.type = "button";
    const ico = ui.el("span", "m-vc-entry-ico");
    ico.appendChild(makeIcon("cards"));
    const txt = ui.el("span", "m-vc-entry-txt");
    txt.appendChild(ui.el("b", "", TITLE));
    txt.appendChild(ui.el("span", "", entryCountText(storeCount, cardCount)));
    const arrow = ui.el("span", "m-vc-entry-arrow");
    arrow.appendChild(makeIcon("chevron"));
    btn.appendChild(ico);
    btn.appendChild(txt);
    btn.appendChild(arrow);
    btn.addEventListener("click", () => {
      if (ctx && typeof ctx.goTab === "function") ctx.goTab(VIEW_ID);
    });
    return btn;
  }

  function setEntryCounts(node, storeCount, cardCount) {
    // 入口已存在时只刷新计数那一行，节点本身原地保留
    const txt = findByClass(node, "m-vc-entry-txt");
    if (!txt) return;
    const lines = (txt.childNodes || []).filter((child) => child.tagName === "SPAN");
    const line = lines[lines.length - 1];
    if (line) line.textContent = entryCountText(storeCount, cardCount);
  }

  function injectOverviewEntry(main, ctx) {
    const ui = UI();
    const boot = (ctx && ctx.boot) || {};
    if (!ui || !main || boot.role !== "sales") return;
    const mountEntry = (storeCount, cardCount) => {
      if (!ctx || ctx.activeView !== "overview") return;
      const existing = findByClass(main, "m-vc-entry");
      if (existing) {
        setEntryCounts(existing, storeCount, cardCount);
        return;
      }
      const node = buildEntryCard(ctx, storeCount, cardCount);
      if (typeof main.insertBefore === "function" && main.firstChild) {
        main.insertBefore(node, main.firstChild);
      } else {
        main.appendChild(node);
      }
    };
    const seq = ++entryReqSeq;
    if (entryCache.expiresAt > Date.now()) {
      mountEntry(entryCache.storeCount, entryCache.cardCount);
      return;
    }
    loadStoreCards("")
      .then((payload) => {
        // 过期代次的响应直接丢弃，绝不拿旧数据覆盖新入口
        if (seq !== entryReqSeq) return;
        entryCache.expiresAt = Date.now() + ENTRY_TTL_MS;
        entryCache.storeCount = Number((payload && payload.store_count) || 0);
        entryCache.cardCount = Number((payload && payload.card_count) || 0);
        mountEntry(entryCache.storeCount, entryCache.cardCount);
      })
      .catch(() => {});
  }

  function resetTransientState() {
    state.payload = null;
    state.customerId = "";
    state.inFlight = false;
    state.renderSeq += 1;
    entryCache.expiresAt = 0;
    entryReqSeq += 1;
  }

  global.SMBMobileVisitCards = {
    VIEW_ID: VIEW_ID,
    TITLE: TITLE,
    FEEDBACK_OPTIONS: FEEDBACK_OPTIONS,
    renderView: renderView,
    decorateMoreHub: decorateMoreHub,
    injectOverviewEntry: injectOverviewEntry,
    resetTransientState: resetTransientState,
  };
})(window);
