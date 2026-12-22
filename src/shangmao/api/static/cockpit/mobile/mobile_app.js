/* 商贸Bot 移动端经营驾驶舱主控制器（375px–430px 竖屏单手看数，纯 DOM 零 innerHTML） */
(function (global) {
  "use strict";

  const API = () => global.SMBAPI;
  const UI = () => global.SMBMobileUI;
  const MC = () => global.SMBMobileCharts;
  const Views = () => global.SMBMobileViews;
  const Mods = () => global.SMBMobileModules;

  const VISIT_CARDS_VIEW = "visit-cards";
  // 虚拟视图：不在 boot.tabs 里，但全岗位可用，数据范围由接口按身份收窄
  const VIRTUAL_VIEWS = new Set([VISIT_CARDS_VIEW]);

  const PRIMARY_NAV_IDS = new Set(["overview", "operations", "products", "modules", "more"]);
  const MORE_SUBVIEWS = new Set([
    "target-profit",
    "weekly",
    "efficiency",
    "finance",
    "procurement",
    "fulfillment",
    "expenses-roi",
    "data-ontology",
  ]);
  const WH_SUPPORTED_TABS = new Set(["procurement", "fulfillment"]);
  const SCOPE_UNSUPPORTED_VIEWS = new Set(["target-profit", "alerts", "data-ontology", "visit-cards"]);

  function isWarehouseSupported(viewId) {
    return WH_SUPPORTED_TABS.has(viewId) || String(viewId || "").startsWith("m:");
  }

  function isScopeUnsupportedView(viewId) {
    return SCOPE_UNSUPPORTED_VIEWS.has(viewId);
  }

  function clearUnsupportedScopeFilters(viewId) {
    if (isScopeUnsupportedView(viewId)) {
      state.filters.dim_node = "";
      state.filters.dimension_as_of = "event_date";
      state.filters.warehouse = "";
      state.filters.category = "";
      state.filters.sku = "";
    } else if (!isWarehouseSupported(viewId) && state.filters.warehouse) {
      state.filters.warehouse = "";
    }
  }

  function isDemoNow() {
    const boot = state.boot;
    if (boot && typeof boot.is_demo === "boolean") return boot.is_demo;
    const api = API();
    return Boolean(api && api.isDemoQuery);
  }

  function redirectToLoginIfUnauth(err) {
    const api = API();
    const msg = err && err.message ? String(err.message) : String(err || "");
    const isUnauth =
      err &&
      (err.status === 401 ||
        (err.status === 403 &&
          (!state.boot || /需要已认证|尚未登录|会话/.test(msg))) ||
        /401|未登录|登录已失效|过期/.test(msg));
    if (
      !isDemoNow() &&
      isUnauth &&
      api &&
      typeof api.redirectToLogin === "function"
    ) {
      return Boolean(api.redirectToLogin());
    }
    return false;
  }

  const state = {
    boot: null,
    theme: "light",
    activeView: "overview",
    parentNav: "overview",
    showZeroSkus: false,
    periodMode: "default", // default | 7d | 30d | custom
    filters: {
      period_start: "",
      period_end: "",
      preset: "",
      dim_key: "",
      dim_node: "",
      dimension_as_of: "event_date",
      warehouse: "",
      sku: "",
      category: "",
    },
  };

  let requestSeq = 0;

  function $(id) {
    return document.getElementById(id);
  }

  function countAdvancedFilters() {
    let n = 0;
    if (state.filters.dim_node) n += 1;
    if (state.filters.dimension_as_of === "current") n += 1;
    if (state.filters.warehouse) n += 1;
    if (state.filters.category) n += 1;
    if (state.filters.sku) n += 1;
    if (state.periodMode === "custom") n += 1;
    return n;
  }

  function updateHeaderAndFilterBar() {
    const titleEl = $("m-page-title");
    const subEl = $("m-period-sub");
    const backBtn = $("m-back-btn");
    const stripEl = $("m-filter-strip");
    const dotEl = $("m-filter-dot");

    const v = state.activeView;
    const isSubPage = MORE_SUBVIEWS.has(v) || v.startsWith("m:") || VIRTUAL_VIEWS.has(v);
    if (backBtn) backBtn.classList.toggle("hidden", !isSubPage);

    if (titleEl) {
      if (v === "modules") titleEl.textContent = "我的模块";
      else if (v === "more") titleEl.textContent = "更多经营视角";
      else if (v === VISIT_CARDS_VIEW) titleEl.textContent = "顺路三卡";
      else if (v.startsWith("m:")) {
        const slug = v.slice(2);
        const mod = ((state.boot && state.boot.custom_modules) || []).find((m) => m.slug === slug);
        titleEl.textContent = mod ? String(mod.title) : "自定义专题";
      } else {
        titleEl.textContent = UI().bizTabTitle(v);
      }
    }

    if (subEl) {
      if (v === VISIT_CARDS_VIEW) subEl.textContent = "一店三卡 · 整店异常已归并";
      else if (state.periodMode === "7d") subEl.textContent = "统计范围：近 7 天";
      else if (state.periodMode === "30d") subEl.textContent = "统计范围：近 30 天";
      else if (state.filters.period_start && state.filters.period_end) {
        const endDate = API().addDays(state.filters.period_end, -1);
        subEl.textContent = `${state.filters.period_start} ~ ${endDate}`;
      } else {
        const cov = state.boot && state.boot.coverage_summary;
        subEl.textContent =
          cov && cov.history_days > 0 && Array.isArray(cov.date_range) && cov.date_range.length === 2
            ? `${cov.date_range[0]} 至 ${cov.date_range[1]}（${cov.history_days}天）`
            : "默认最近有数月";
      }
    }

    if (stripEl) {
      stripEl.classList.toggle("hidden", v === "more" || v === "modules" || v === VISIT_CARDS_VIEW);
    }

    document.querySelectorAll(".m-preset-btn").forEach((btn) => {
      btn.classList.toggle("on", btn.dataset.preset === state.periodMode);
    });

    if (dotEl) {
      const cnt = countAdvancedFilters();
      dotEl.textContent = String(cnt);
      dotEl.classList.toggle("hidden", cnt === 0);
    }

    // 底部 5 格高亮
    const activeBottom =
      MORE_SUBVIEWS.has(v) || VIRTUAL_VIEWS.has(v) ? "more" : v.startsWith("m:") ? "modules" : v;
    document.querySelectorAll(".m-tab-btn").forEach((btn) => {
      btn.classList.toggle("on", btn.dataset.nav === activeBottom);
    });
  }

  function updateNavBadges() {
    const tabs = (state.boot && state.boot.tabs) || [];
    const opsTab = tabs.find((t) => t.id === "operations");
    const opsBadge = $("m-nav-badge-ops");
    if (opsBadge) {
      const cnt = opsTab ? Number(opsTab.badge_count || 0) : 0;
      opsBadge.textContent = cnt > 99 ? "99+" : String(cnt);
      opsBadge.classList.toggle("hidden", cnt <= 0);
    }

    let moreAlerts = 0;
    tabs.forEach((t) => {
      if (MORE_SUBVIEWS.has(t.id)) moreAlerts += Number(t.badge_count || 0);
    });
    const moreBadge = $("m-nav-badge-more");
    if (moreBadge) {
      moreBadge.textContent = moreAlerts > 99 ? "99+" : String(moreAlerts);
      moreBadge.classList.toggle("hidden", moreAlerts <= 0);
    }
  }

  function renderDisclosure(disc) {
    const box = $("m-disclosure");
    if (!box) return;
    if (!disc) {
      box.classList.add("hidden");
      return;
    }
    $("m-disc-cutoff").textContent = `截数时点：${disc.cutoff_at || "—"}`;
    $("m-disc-caliber").textContent = `口径：${UI().bizSanitizeText(disc.caliber_note || "—")}`;
    const notes = [];
    if (disc.quarantine_pending_rows != null && disc.quarantine_pending_rows > 0) {
      notes.push(
        `挂起待核 ${disc.quarantine_pending_rows} 行` +
          (disc.quarantine_pending_amount_cents != null
            ? `（${UI().fmtYuan(disc.quarantine_pending_amount_cents)}）`
            : ""),
      );
    }
    if (disc.unbound_dimension_rows > 0) notes.push(`未归属区域/维度 ${disc.unbound_dimension_rows} 行`);
    if (disc.missing_expiry_rows > 0) notes.push(`缺效期批次 ${disc.missing_expiry_rows} 条`);
    if (disc.note) notes.push(UI().bizSanitizeText(disc.note));
    $("m-disc-note").textContent = notes.join(" · ");
    box.classList.remove("hidden");
  }

  function openFilterSheet() {
    const f = (state.boot && state.boot.filters) || {};
    const draft = Object.assign({}, state.filters);
    let draftMode = state.periodMode;
    const scopeUnsupported = isScopeUnsupportedView(state.activeView);
    const whAllowed = !scopeUnsupported && isWarehouseSupported(state.activeView);

    const nodes = [];
    if (scopeUnsupported) {
      nodes.push(
        UI().el(
          "div",
          "m-sub",
          "当前视角按全公司（全品牌/业务员）核算，暂不支持按区域、归属口径、仓库、品类或单品筛选。",
        ),
      );
    }

    // 1. 按月快捷
    const monthField = UI().el("label", "m-field", "月份快捷选择");
    const monthSel = document.createElement("select");
    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = "自定义日期 / 保持当前";
    monthSel.appendChild(defOpt);
    (f.months || []).forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m;
      opt.textContent = `${m} 整月`;
      monthSel.appendChild(opt);
    });
    monthField.appendChild(monthSel);
    nodes.push(monthField);

    // 2. 起止日期
    const dateRow = UI().el("div", "m-field-row");
    const psField = UI().el("label", "m-field", "起日");
    const psInp = document.createElement("input");
    psInp.type = "date";
    psInp.value = draft.period_start || "";
    psField.appendChild(psInp);

    const peField = UI().el("label", "m-field", "止日（不含）");
    const peInp = document.createElement("input");
    peInp.type = "date";
    peInp.value = draft.period_end || "";
    peField.appendChild(peInp);

    dateRow.appendChild(psField);
    dateRow.appendChild(peField);
    nodes.push(dateRow);

    monthSel.addEventListener("change", () => {
      const m = monthSel.value;
      if (!m) return;
      const parts = m.split("-").map(Number);
      if (parts.length !== 2) return;
      const y = parts[0];
      const mo = parts[1];
      const start = `${y}-${String(mo).padStart(2, "0")}-01`;
      const ny = mo === 12 ? y + 1 : y;
      const nm = mo === 12 ? 1 : mo + 1;
      const end = `${ny}-${String(nm).padStart(2, "0")}-01`;
      psInp.value = start;
      peInp.value = end;
      draft.preset = "";
      draftMode = "custom";
    });
    psInp.addEventListener("change", () => {
      draft.preset = "";
      draftMode = "custom";
    });
    peInp.addEventListener("change", () => {
      draft.preset = "";
      draftMode = "custom";
    });

    // 3. 区域/分析维度与节点
    const dimField = UI().el("label", "m-field", "分析维度");
    const dimSel = document.createElement("select");
    dimSel.disabled = scopeUnsupported;
    const dimAll = document.createElement("option");
    dimAll.value = "";
    dimAll.textContent = "全量（不分组）";
    dimSel.appendChild(dimAll);
    (f.dimensions || []).forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.dim_key;
      opt.textContent = d.name || UI().BIZ_DIM_LABELS[d.dim_key] || d.dim_key;
      if (d.dim_key === draft.dim_key) opt.selected = true;
      dimSel.appendChild(opt);
    });
    dimField.appendChild(dimSel);
    nodes.push(dimField);

    const nodeField = UI().el("label", "m-field", "区域 / 节点筛选");
    const nodeSel = document.createElement("select");
    nodeSel.disabled = scopeUnsupported;
    function refillNodes() {
      nodeSel.replaceChildren();
      const allOpt = document.createElement("option");
      allOpt.value = "";
      allOpt.textContent = "全部节点";
      nodeSel.appendChild(allOpt);
      const dim = (f.dimensions || []).find((d) => d.dim_key === dimSel.value);
      if (dim) {
        (dim.nodes || []).forEach((nd) => {
          const opt = document.createElement("option");
          opt.value = nd.code;
          opt.textContent = nd.name;
          if (nd.code === draft.dim_node) opt.selected = true;
          nodeSel.appendChild(opt);
        });
      }
    }
    refillNodes();
    dimSel.addEventListener("change", () => {
      draft.dim_node = "";
      refillNodes();
    });
    nodeField.appendChild(nodeSel);
    nodes.push(nodeField);

    // 4. 归属口径
    const asofField = UI().el("label", "m-field", "归属口径");
    const asofSel = document.createElement("select");
    asofSel.disabled = scopeUnsupported;
    [
      ["event_date", "按业务发生日归属"],
      ["current", "按现行归属重分类"],
    ].forEach(([val, lbl]) => {
      const opt = document.createElement("option");
      opt.value = val;
      opt.textContent = lbl;
      if (val === draft.dimension_as_of) opt.selected = true;
      asofSel.appendChild(opt);
    });
    asofField.appendChild(asofSel);
    nodes.push(asofField);

    // 5. 仓库（采购/仓配及自定义模块视角生效）
    const whField = UI().el(
      "label",
      "m-field",
      whAllowed ? "仓库" : "仓库（仅库存与采购/仓配/自定义专题生效）",
    );
    const whSel = document.createElement("select");
    whSel.disabled = !whAllowed;
    const whAll = document.createElement("option");
    whAll.value = "";
    whAll.textContent = "全部仓库";
    whSel.appendChild(whAll);
    (f.warehouses || []).forEach((w) => {
      const opt = document.createElement("option");
      opt.value = w;
      opt.textContent = w;
      if (w === draft.warehouse && whAllowed) opt.selected = true;
      whSel.appendChild(opt);
    });
    whField.appendChild(whSel);
    nodes.push(whField);

    // 6. 品类与商品
    const catField = UI().el("label", "m-field", "商品品类");
    const catSel = document.createElement("select");
    catSel.disabled = scopeUnsupported;
    const catAll = document.createElement("option");
    catAll.value = "";
    catAll.textContent = "全部品类";
    catSel.appendChild(catAll);
    (f.categories || []).forEach((c) => {
      const opt = document.createElement("option");
      opt.value = c;
      opt.textContent = c;
      if (c === draft.category) opt.selected = true;
      catSel.appendChild(opt);
    });
    catField.appendChild(catSel);
    nodes.push(catField);

    const skuField = UI().el("label", "m-field", "指定商品");
    const skuSel = document.createElement("select");
    skuSel.disabled = scopeUnsupported;
    const skuAll = document.createElement("option");
    skuAll.value = "";
    skuAll.textContent =
      f.skus_total_count && f.skus && f.skus_total_count > f.skus.length
        ? `全部商品（热销前 ${f.skus.length} / 共 ${f.skus_total_count} 品）`
        : "全部商品";
    skuSel.appendChild(skuAll);
    (f.skus || []).forEach((s) => {
      const opt = document.createElement("option");
      opt.value = s.sku;
      const nm = String(s.name || "").trim();
      opt.textContent = nm && nm !== s.sku ? `${nm}（${s.sku}）` : s.sku;
      if (s.sku === draft.sku) opt.selected = true;
      skuSel.appendChild(opt);
    });
    skuField.appendChild(skuSel);
    nodes.push(skuField);

    const resetBtn = UI().el("button", "m-btn m-btn-ghost", "重置");
    resetBtn.type = "button";
    resetBtn.style.flex = "1";
    resetBtn.addEventListener("click", () => {
      state.periodMode = "default";
      state.filters.preset = "";
      state.filters.period_start = f.default_period_start || "";
      state.filters.period_end = f.default_period_end || "";
      state.filters.dim_key = (f.dimensions || []).some((d) => d.dim_key === "route") ? "route" : "";
      state.filters.dim_node = "";
      state.filters.dimension_as_of = "event_date";
      state.filters.warehouse = "";
      state.filters.category = "";
      state.filters.sku = "";
      UI().closeSheet();
      loadActiveView();
    });

    const applyBtn = UI().el("button", "m-btn m-btn-primary", "应用筛选");
    applyBtn.type = "button";
    applyBtn.id = "m-btn-filter-apply";
    applyBtn.style.flex = "2";
    applyBtn.addEventListener("click", () => {
      if (draftMode === "custom") {
        if (!psInp.value || !peInp.value) {
          UI().showToast("请同时填写起日与止日");
          return;
        }
        if (psInp.value >= peInp.value) {
          UI().showToast("起日必须早于止日");
          return;
        }
        state.periodMode = "custom";
        state.filters.preset = "";
        state.filters.period_start = psInp.value;
        state.filters.period_end = peInp.value;
      }
      if (scopeUnsupported) {
        clearUnsupportedScopeFilters(state.activeView);
      } else {
        state.filters.dim_key = dimSel.value;
        state.filters.dim_node = nodeSel.value;
        state.filters.dimension_as_of = asofSel.value;
        state.filters.warehouse = whAllowed ? whSel.value : "";
        state.filters.category = catSel.value;
        state.filters.sku = skuSel.value;
      }
      UI().closeSheet();
      loadActiveView();
    });

    UI().openSheet("高级筛选条件", nodes, [resetBtn, applyBtn]);
  }

  function makeViewContext() {
    return {
      boot: state.boot,
      filters: state.filters,
      get showZeroSkus() {
        return state.showZeroSkus;
      },
      set showZeroSkus(v) {
        state.showZeroSkus = Boolean(v);
      },
      goTab: (tabId) => goView(tabId),
      reload: () => loadActiveView(),
      get activeView() {
        return state.activeView;
      },
      refreshModules: async (targetSlug, openTarget) => {
        const res = await API().get("/api/workbench/modules");
        if (state.boot) {
          state.boot.custom_modules = res.modules || [];
          if (res.capabilities) state.boot.module_caps = res.capabilities;
        }
        if (openTarget && targetSlug) {
          goView(`m:${targetSlug}`);
        } else if (state.activeView === "modules" || state.activeView.startsWith("m:")) {
          goView(targetSlug && openTarget ? `m:${targetSlug}` : "modules");
        }
      },
    };
  }

  function goView(viewId) {
    if (
      !viewId.startsWith("m:") &&
      viewId !== "modules" &&
      viewId !== "more" &&
      !VIRTUAL_VIEWS.has(viewId) &&
      state.boot &&
      Array.isArray(state.boot.tabs)
    ) {
      const targetTab = state.boot.tabs.find((t) => t.id === viewId);
      if (!targetTab) {
        UI().showToast("当前岗位无权访问该视角");
        return;
      }
      if (targetTab.status === "locked") {
        UI().openLockedTabGuide(targetTab);
        return;
      }
    }
    if (PRIMARY_NAV_IDS.has(viewId)) {
      state.parentNav = viewId;
    } else if (MORE_SUBVIEWS.has(viewId) || VIRTUAL_VIEWS.has(viewId)) {
      state.parentNav = "more";
    } else if (viewId.startsWith("m:")) {
      state.parentNav = "modules";
    }
    clearUnsupportedScopeFilters(viewId);
    state.activeView = viewId;
    global.scrollTo({ top: 0, behavior: "auto" });
    loadActiveView();
  }

  async function loadActiveView() {
    const view = state.activeView;
    const seq = ++requestSeq;
    const main = $("m-main");
    if (!main) return;

    updateHeaderAndFilterBar();
    MC().disposeAll();

    const ctx = makeViewContext();
    if (view === "more") {
      renderDisclosure(null);
      Views().renderMoreHub(main, ctx);
      if (global.SMBMobileVisitCards) {
        global.SMBMobileVisitCards.decorateMoreHub(main, ctx);
      }
      return;
    }
    if (view === "modules") {
      renderDisclosure(null);
      Mods().renderModulesHome(main, ctx);
      return;
    }

    main.replaceChildren(UI().el("div", "m-loading", "正在计算确定性经营指标…"));
    try {
      if (view.startsWith("m:")) {
        const slug = view.slice(2);
        const modEnv = await API().get(`/api/workbench/modules/${encodeURIComponent(slug)}/data`, state.filters);
        if (seq !== requestSeq || state.activeView !== view) return;
        const firstDisc = modEnv.widgets && modEnv.widgets.length ? modEnv.widgets[0].disclosure : null;
        renderDisclosure(firstDisc);

        const caps = (state.boot && state.boot.module_caps) || {};
        const mod = modEnv.module || {};
        const actions = [];
        const canEditThis =
          caps.can_publish ||
          (caps.can_create && mod.created_by === (state.boot && state.boot.user_id) && mod.status !== "published");
        if (canEditThis && typeof Mods().openAiComposer === "function") {
          actions.push({
            label: "AI 调整此页",
            primary: true,
            onClick: () => Mods().openAiComposer(ctx, slug),
          });
        }
        if (caps.can_publish && mod.status !== "archived") {
          actions.push({
            label: "下架模块",
            danger: true,
            onClick: async () => {
              if (
                typeof global.confirm === "function" &&
                !global.confirm(`确认将「${mod.title || slug}」下架吗？（可在电脑版版本记录中随时回滚恢复）`)
              ) {
                return;
              }
              try {
                await API().post(
                  `/api/workbench/modules/${encodeURIComponent(slug)}/archive`,
                  { expected_version: mod.spec_version, reason: "手机端快捷下架" },
                  { "If-Match": String(mod.spec_version) },
                );
                UI().showToast("模块已下架");
                await ctx.refreshModules(null, false);
              } catch (err) {
                UI().showToast(`下架失败：${err && err.message ? err.message : err}`, 3000);
              }
            },
          });
        }
        Mods().renderModuleEnvelope(main, modEnv, { actions });
        return;
      }

      if (view === VISIT_CARDS_VIEW) {
        renderDisclosure(null);
        const Cards = global.SMBMobileVisitCards;
        if (Cards && typeof Cards.renderView === "function") {
          await Cards.renderView(main, ctx);
        } else {
          main.replaceChildren(UI().el("div", "m-empty", "顺路三卡组件尚未就绪，请刷新后重试。"));
        }
        return;
      }

      const env = await API().get(`/api/workbench/${view}`, state.filters);
      if (seq !== requestSeq || state.activeView !== view) return;
      renderDisclosure(env.disclosure);

      const v = Views();
      if (view === "overview") {
        v.renderOverview(main, env, ctx);
        if (global.SMBMobileVisitCards) {
          global.SMBMobileVisitCards.injectOverviewEntry(main, ctx);
        }
      } else if (view === "operations") v.renderOperations(main, env, ctx);
      else if (view === "products") v.renderProducts(main, env, ctx);
      else if (view === "weekly" && v.renderWeekly) v.renderWeekly(main, env, ctx);
      else if (view === "efficiency" && v.renderEfficiency) v.renderEfficiency(main, env, ctx);
      else if (view === "finance" && v.renderFinance) v.renderFinance(main, env, ctx);
      else if (view === "procurement" && v.renderProcurement) v.renderProcurement(main, env, ctx);
      else if (view === "fulfillment" && v.renderFulfillment) v.renderFulfillment(main, env, ctx);
      else if (view === "expenses-roi" && v.renderExpensesRoi) v.renderExpensesRoi(main, env, ctx);
      else if (view === "target-profit") renderMobileTargetProfitFallback(main, env);
      else if (view === "data-ontology" && v.renderDataOntology) v.renderDataOntology(main, env, ctx);
      else main.replaceChildren(UI().el("div", "m-empty", `视角 ${view} 暂未就绪`));
    } catch (err) {
      if (seq !== requestSeq || state.activeView !== view) return;
      if (redirectToLoginIfUnauth(err)) return;
      const viewLabel = view === VISIT_CARDS_VIEW ? "顺路三卡" : UI().bizTabTitle(view);
      const box = UI().el("div", "m-miss-box");
      box.appendChild(UI().el("h4", "", `无法加载「${viewLabel}」`));
      box.appendChild(UI().el("p", "", err && err.message ? err.message : String(err)));
      main.replaceChildren(box);
    }
  }

  function renderMobileTargetProfitFallback(main, env) {
    const ui = UI();
    function showProgress(card, row, name) {
      const target = row.net_sales_target_cents ?? row.target_amount_cents ?? row.net_sales_target_amount_cents;
      const pct = row.completion_pct;
      const achieved = row.achieved === true;
      const pending = pct == null || (pct >= 100 && !achieved);
      const label = !pending ? `完成 ${pct}%`
        : pct != null ? "待核" : target == null ? "未设目标" : target <= 0 ? "目标无效" : "实绩待核";
      card.appendChild(ui.el("div", "m-card-title", `${name} · ${label}`));
      if (pending) return;
      const gap = row.remaining_cents ?? row.net_sales_remaining_cents;
      const suffix = gap > 0 ? ` · 还差 ${ui.fmtYuan(gap)}` : "";
      const missed = row.pace_hint === "missed";
      const desc = missed ? "未达标" : row.pace_hint === "need_speedup" ? "需提速" : "进行中";
      card.appendChild(ui.el("span", achieved ? "m-pill p-g" : missed ? "m-pill p-r" : "m-pill p-o",
        achieved ? "已达标" : desc + suffix));
    }
    const wrap = ui.el("div", "m-stack");
    const d = (env && env.data) || {};
    if (!env || !env.availability || env.availability.status === "locked") {
      wrap.appendChild(ui.el("div", "m-empty", (env && env.availability && env.availability.unlock_hint) || "请先导入销售明细与商品主档"));
      main.replaceChildren(wrap);
      return;
    }
    const hd = ui.el("div", "m-card");
    hd.appendChild(ui.el("div", "m-card-title", `目标与毛利（${d.anchor_period || "当前账期"}）`));
    if (d.view_mode === "sales_self" || d.view_mode === "sales_preview") {
      const goals = d.goals || [];
      hd.appendChild(ui.el("div", "m-sub", `个人负责 ${goals.length} 个品牌目标；补齐缺品高潜店请看下方清单。`));
      wrap.appendChild(hd);
      if (!goals.length) {
        wrap.appendChild(ui.el("div", "m-empty", "当前账期暂未分配个人品牌目标或主档待接入"));
      }
      goals.forEach((g) => {
        const c = ui.el("div", "m-card");
        showProgress(c, g, g.brand_display || g.brand_key);
        c.appendChild(ui.el("div", "m-sub", `净销 ${ui.fmtYuan(g.actual_net_sales_cents)} / 目标 ${ui.fmtYuan(g.net_sales_target_cents)} · 开单 ${g.actual_dist_stores} 家`));
        wrap.appendChild(c);
      });
      const gaps = d.gap_stores || [];
      if (gaps.length) {
        const gc = ui.el("div", "m-card");
        gc.appendChild(ui.el("div", "m-card-title", `待补铺货门店（${gaps.length} 家）`));
        gaps.slice(0, 8).forEach((s) => {
          gc.appendChild(ui.el("div", "m-sub", `${s.customer_name}：缺 ${s.missing_a_count} 品（${(s.missing_a_names || []).join("、")}）`));
        });
        wrap.appendChild(gc);
      }
    } else {
      const brands = d.brands || [];
      hd.appendChild(ui.el("div", "m-sub", `当前跟进 ${brands.length} 个品牌；桌面端支持完整品牌抽屉、厂投试算与老板拍板。`));
      wrap.appendChild(hd);
      if (!brands.length) {
        wrap.appendChild(ui.el("div", "m-empty", "当前账期暂无品牌目标数据"));
      }
      brands.slice(0, 12).forEach((b) => {
        const bc = ui.el("div", "m-card");
        showProgress(bc, b, b.brand_display);
        const info = b.risk_label || b.non_finance_risk_label || "";
        bc.appendChild(ui.el("div", "m-sub", `${b.category_label} · ${info}`));
        wrap.appendChild(bc);
      });
      if (brands.length > 12) {
        const moreCard = ui.el("div", "m-card");
        moreCard.appendChild(
          ui.el(
            "div",
            "m-sub",
            `移动端展示前 12 个重点品牌（共 ${brands.length} 个），完整清单请切换桌面端查看。`,
          ),
        );
        wrap.appendChild(moreCard);
      }
    }
    main.replaceChildren(wrap);
  }

  function applyTheme(theme, reloadCharts) {
    const t = theme === "dark" ? "dark" : "light";
    state.theme = t;
    if (document.documentElement) {
      document.documentElement.setAttribute("data-theme", t);
    }
    try {
      if (typeof global.localStorage !== "undefined" && global.localStorage) {
        global.localStorage.setItem("smb_cockpit_theme", t);
      }
    } catch (_e) {
      /* ignore */
    }
    const moon = $("m-theme-ico-moon");
    const sun = $("m-theme-ico-sun");
    if (moon) moon.classList.toggle("hidden", t === "dark");
    if (sun) sun.classList.toggle("hidden", t !== "dark");
    const btn = $("m-btn-theme");
    if (btn) {
      btn.title = t === "dark" ? "切换浅色主题" : "切换深色主题";
      btn.setAttribute("aria-label", btn.title);
    }
    if (global.SMBAIAdvisor && typeof global.SMBAIAdvisor.syncTheme === "function") {
      global.SMBAIAdvisor.syncTheme(t);
    }
    if (reloadCharts && state.boot) {
      loadActiveView();
    }
  }

  function initTheme() {
    let initial = "light";
    try {
      if (typeof global.localStorage !== "undefined" && global.localStorage) {
        const stored = global.localStorage.getItem("smb_cockpit_theme");
        if (stored === "dark" || stored === "light") initial = stored;
      }
    } catch (_e) {
      /* ignore */
    }
    applyTheme(initial, false);
  }

  function bindEvents() {
    const themeBtn = $("m-btn-theme");
    if (themeBtn) {
      themeBtn.addEventListener("click", () => {
        applyTheme(state.theme === "dark" ? "light" : "dark", true);
      });
    }

    const closeBtn = $("m-sheet-close");
    const backdrop = $("m-sheet-backdrop");
    if (closeBtn) closeBtn.addEventListener("click", UI().closeSheet);
    if (backdrop) backdrop.addEventListener("click", UI().closeSheet);

    const backBtn = $("m-back-btn");
    if (backBtn) {
      backBtn.addEventListener("click", () => {
        if (state.activeView.startsWith("m:")) goView("modules");
        else if (MORE_SUBVIEWS.has(state.activeView) || VIRTUAL_VIEWS.has(state.activeView)) goView("more");
        else goView("overview");
      });
    }

    document.querySelectorAll(".m-tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nav = btn.dataset.nav;
        if (nav) goView(nav);
      });
    });

    document.querySelectorAll(".m-preset-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.preset || "default";
        const f = (state.boot && state.boot.filters) || {};
        state.periodMode = mode;
        if (mode === "7d" || mode === "30d") {
          state.filters.preset = mode;
          state.filters.period_start = "";
          state.filters.period_end = "";
        } else {
          state.filters.preset = "";
          state.filters.period_start = f.default_period_start || "";
          state.filters.period_end = f.default_period_end || "";
        }
        loadActiveView();
      });
    });

    const fltBtn = $("m-btn-filter");
    if (fltBtn) fltBtn.addEventListener("click", openFilterSheet);
  }

  async function boot() {
    initTheme();
    bindEvents();
    try {
      state.boot = await API().get("/api/workbench/bootstrap");
      if (API() && typeof API().setServerDemoMode === "function") {
        API().setServerDemoMode(state.boot && state.boot.is_demo);
      }
      const roleLbl = UI().ROLE_LABELS[state.boot.role] || state.boot.role || "";
      const pill = $("m-role-pill");
      if (pill && pill.dataset.smbUnifiedBound !== "1") {
        pill.textContent = state.boot.is_demo ? `演示 · ${roleLbl} ▾` : `${roleLbl} ▾`;
      }
      const f = state.boot.filters || {};
      state.filters.period_start = f.default_period_start || "";
      state.filters.period_end = f.default_period_end || "";
      if ((f.dimensions || []).some((d) => d.dim_key === "route")) {
        state.filters.dim_key = "route";
      }
      updateNavBadges();
      loadActiveView();
      if (global.SMBAIAdvisor && typeof global.SMBAIAdvisor.init === "function") {
        global.SMBAIAdvisor.init({
          getRole: () => (state.boot && state.boot.role) || "boss",
          isDemo: () => isDemoNow(),
          getFilters: () => Object.assign({}, state.filters),
          goTab: (tabId) => {
            if (tabId === "alerts") {
              openMobileAlertsSheet();
              return;
            }
            if (PRIMARY_NAV_IDS.has(tabId) || MORE_SUBVIEWS.has(tabId) || VIRTUAL_VIEWS.has(tabId)) {
              goView(tabId);
              return;
            }
            const link = UI().el("a", "m-btn-primary", "前往电脑版完整工作台 →");
            link.setAttribute("href", API().withDemo("/cockpit?desktop=1"));
            link.style.display = "block";
            link.style.textAlign = "center";
            link.style.textDecoration = "none";
            const tip = UI().el(
              "p",
              "",
              "该专题的批量处置操作建议在电脑端经营驾驶舱完成，你也可以直接在当前参谋对话中继续追问明细。",
            );
            UI().openSheet("打开完整工作台", [tip, link]);
          },
          openMcpGuide: () => {
            const p1 = UI().el(
              "p",
              "",
              "手机端专注快速看数与追问；如需在电脑端 Claude / Cursor / WorkBuddy 接入本机只读 MCP 查账，请使用电脑浏览器访问驾驶舱右上角「连接电脑 AI 助手」获取只读密钥与配置片段。",
            );
            const deskLink = UI().el("a", "m-btn-primary", "打开电脑版获取 MCP 配置 →");
            deskLink.setAttribute("href", API().withDemo("/cockpit?desktop=1"));
            deskLink.style.display = "block";
            deskLink.style.textAlign = "center";
            deskLink.style.textDecoration = "none";
            UI().openSheet("连接电脑 AI 助手（MCP）", [p1, deskLink]);
          },
          openAttribution: (sku, scopeFilters) =>
            UI().openAttributionSheet(
              scopeFilters && typeof scopeFilters === "object" ? scopeFilters : state.filters,
              sku || "",
              "",
            ),
          openReceipt: (docRef) => {
            if (docRef) UI().openDetailSheet(docRef, "");
          },
          openErpGuide: () => {
            UI().openWorkBuddySheet(
              "接入自家 ERP 与扩展经营报表",
              "通过 WorkBuddy 按规范核对表头与口径后安全导入，全视角自动点亮。",
              ["std_sales_orders", "std_sales_order_lines", "std_inventory_snapshots"],
            );
          },
        });
        API()
          .get("/api/workbench/alerts", state.filters)
          .then((al) => {
            const cnt = (al && al.summary && al.summary.active_count) || 0;
            if (global.SMBAIAdvisor && typeof global.SMBAIAdvisor.syncAlertBadge === "function") {
              global.SMBAIAdvisor.syncAlertBadge(cnt);
            }
          })
          .catch(() => {});
      }
    } catch (err) {
      if (!isDemoNow()) {
        try {
          const stResp = await fetch("/api/auth/status", { credentials: "same-origin" });
          if (stResp.ok) {
            const st = await stResp.json();
            if (st && st.needs_setup && typeof API().redirectToSetup === "function") {
              API().redirectToSetup();
              return;
            }
          }
        } catch (_stErr) {
          /* ignore and fall through */
        }
      }
      if (redirectToLoginIfUnauth(err)) return;
      const box = UI().el("div", "m-miss-box");
      box.appendChild(UI().el("h4", "", "尚未登录或会话已失效"));
      box.appendChild(
        UI().el(
          "p",
          "",
          `${err && err.message ? err.message : String(err)}。请先使用员工账号登录，或打开只读演示模式。`,
        ),
      );
      const loginLink = UI().el("a", "m-btn-primary", "前往员工登录");
      loginLink.setAttribute("href", "/login?next=/m");
      loginLink.style.display = "inline-block";
      loginLink.style.marginTop = "10px";
      loginLink.style.textDecoration = "none";
      box.appendChild(loginLink);
      const setupLink = UI().el("a", "m-btn-ghost", "首次开箱初始化");
      setupLink.setAttribute("href", "/setup");
      setupLink.style.display = "inline-block";
      setupLink.style.marginTop = "10px";
      setupLink.style.marginLeft = "8px";
      setupLink.style.textDecoration = "none";
      box.appendChild(setupLink);
      $("m-main").replaceChildren(box);
    }
  }

  function openMobileAlertsSheet() {
    const loading = UI().el("div", "m-loading", "正在加载风险预警雷达…");
    UI().openSheet("经营风险预警", [loading]);
    const cleanF = Object.assign({}, state.filters, {
      dim_node: "",
      warehouse: "",
      category: "",
      sku: "",
    });
    API()
      .get("/api/workbench/alerts", cleanF)
      .then((al) => {
        const items = Array.isArray(al && al.active_alerts) ? al.active_alerts : [];
        const nodes = [];
        if (!items.length) {
          nodes.push(UI().el("p", "", "截至当前截数日，权限范围内暂无待处理风险预警。"));
        } else {
          const sum = (al && al.summary) || {};
          nodes.push(
            UI().el(
              "p",
              "m-sub",
              `共 ${sum.active_count || items.length} 项待处理风险（其中高危 ${sum.critical_count || 0} 项）。`,
            ),
          );
          items.slice(0, 12).forEach((it) => {
            const card = UI().el("div", "m-card");
            const sev = it.severity === "critical" ? "高危" : "关注";
            card.appendChild(
              UI().el("strong", "", `[${sev} · ${it.category_label || "预警"}] ${it.title || ""}`),
            );
            if (it.suggested_action) {
              card.appendChild(UI().el("p", "m-sub", `建议：${it.suggested_action}`));
            }
            nodes.push(card);
          });
        }
        const deskLink = UI().el("a", "m-btn-ghost", "去电脑版批量派单/闭环 →");
        deskLink.setAttribute("href", API().withDemo("/cockpit?desktop=1"));
        deskLink.style.display = "block";
        deskLink.style.textAlign = "center";
        deskLink.style.textDecoration = "none";
        nodes.push(deskLink);
        UI().openSheet("经营风险预警", nodes);
      })
      .catch((err) => {
        UI().openSheet("经营风险预警", [
          UI().el("p", "", `加载风险预警失败：${err && err.message ? err.message : String(err)}`),
        ]);
      });
  }

  document.addEventListener("DOMContentLoaded", boot);
})(window);
