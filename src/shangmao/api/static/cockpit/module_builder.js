/* 商贸Bot 自定义经营模块工作台（WO-46 离线积木 + WO-47 AI 引导对话定制，纯 DOM 零 innerHTML） */
(function (global) {
  "use strict";

  let activeBuilderSeq = 0;

  const WIDGET_LABELS = {
    kpi_strip: "核心指标卡",
    hbar: "横向排行柱图",
    bar_line: "趋势柱线图",
    scatter_quadrant: "四象限散点图",
    pareto: "帕累托 ABC 图",
    heatmap: "热力矩阵图",
    donut: "环形占比图",
    waterfall: "损益瀑布桥",
    funnel_compare: "履约漏斗对比",
    data_table: "明细数据表",
  };

  const ROLE_LABELS = {
    boss: "老板",
    admin: "管理员",
    finance: "财务",
    scm: "供应链",
    ops: "运营",
    sales: "业务员",
  };

  const MENU_GROUP_LABELS = {
    custom: "我的专题",
    boss_topic: "老板经营专题",
    ops_board: "运营看板",
    finance_board: "财务专题",
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function makeDefaultWidget(ds, idx) {
    const params = {};
    if (
      [
        "sales.route_distribution",
        "sales.daily_trend",
        "stores.quadrant",
        "stores.daily_heatmap",
        "products.quadrant_matrix",
        "products.sku_heatmap",
        "team.order_taker_ranking",
        "stock.valuation_summary",
        "finance.ar_top_balances",
      ].includes(ds.dataset_id)
    ) {
      params.limit = 15;
    } else if (
      ["stores.warning_list", "stores.reorder_overdue", "fulfillment.inventory_moves"].includes(
        ds.dataset_id
      )
    ) {
      params.limit = 20;
    } else if (ds.dataset_id === "products.pareto_abc") {
      params.limit = 15;
    } else if (ds.dataset_id === "stock.health_alerts") {
      params.limit = 30;
      params.status_filter = "alerts_only";
    }
    return {
      id: `w_${idx}_${Date.now().toString(36).slice(-4)}`,
      widget_type: ds.default_widget,
      title: ds.title.slice(0, 40),
      dataset_id: ds.dataset_id,
      params,
      layout: {
        pc_cols: ds.default_widget === "kpi_strip" ? 12 : 6,
        mobile_priority: Math.min(5, idx + 1),
        mobile_default_rows: 8,
      },
    };
  }

  function cloneSectionsFromSpec(spec, fallbackDatasets) {
    const rawSections = spec && Array.isArray(spec.sections) ? spec.sections : [];
    const cleaned = rawSections
      .map((s, si) => ({
        id: String((s && s.id) || `sec_${si + 1}`),
        title: String((s && s.title) || "模块内容"),
        widgets: ((s && s.widgets) || []).map((w) => JSON.parse(JSON.stringify(w))),
      }))
      .filter((s) => s.widgets.length > 0);
    if (cleaned.length) return cleaned;
    return [
      {
        id: "sec_custom",
        title: "模块内容",
        widgets: fallbackDatasets && fallbackDatasets.length ? [makeDefaultWidget(fallbackDatasets[0], 0)] : [],
      },
    ];
  }

  function flattenWidgetsWithSection(sections) {
    const out = [];
    (sections || []).forEach((sec, si) => {
      (sec.widgets || []).forEach((w, wi) => {
        out.push({ sec, secIndex: si, widget: w, widgetIndex: wi });
      });
    });
    return out;
  }

  function computeEffectiveRoles(sections, catalogMap) {
    const items = flattenWidgetsWithSection(sections);
    let eff = null;
    items.forEach(({ widget }) => {
      const ds = catalogMap.get(widget.dataset_id);
      if (!ds) return;
      const set = new Set(ds.allowed_roles || []);
      eff = eff === null ? set : new Set([...eff].filter((r) => set.has(r)));
    });
    return eff ? [...eff] : [];
  }

  function buildStarterChips(catalogMap, isEditing) {
    if (isEditing) {
      const chips = [];
      if (catalogMap.has("stores.warning_list")) chips.push("再补充一张沉默与下滑门店预警明细表");
      if (catalogMap.has("products.pareto_abc")) chips.push("加一张核心商品帕累托 ABC 贡献图");
      if (catalogMap.has("stock.health_alerts")) chips.push("再加一个库存缺货与临期预警表");
      if (catalogMap.has("finance.ar_top_balances")) chips.push("补充一张客户应收账款重点排行");
      return chips.slice(0, 4);
    }
    const chips = [];
    if (catalogMap.has("stores.warning_list") || catalogMap.has("stores.quadrant")) {
      chips.push("给我建一个重点门店巡检和沉默预警看板");
    }
    if (catalogMap.has("products.pareto_abc") || catalogMap.has("products.quadrant_matrix")) {
      chips.push("做一个商品动销排行与铺货结构分析页");
    }
    if (catalogMap.has("stock.health_alerts") || catalogMap.has("stock.valuation_summary")) {
      chips.push("加一个库存积压和临期缺货预警专题");
    }
    if (catalogMap.has("finance.kpi_summary") || catalogMap.has("finance.margin_waterfall")) {
      chips.push("帮我拼一个毛利瀑布和应收账款专报");
    }
    if (catalogMap.has("team.order_taker_ranking") || catalogMap.has("team.kpi_summary")) {
      chips.push("给我建一个业务人效与接单排行模块");
    }
    if (catalogMap.has("sales.daily_trend") && chips.length < 4) {
      chips.push("看近一段时间的每日销售走势和线路分布");
    }
    return chips.slice(0, 5);
  }

  function disposeDrawerCharts(drawerBody) {
    if (global.SMBCharts && typeof global.SMBCharts.disposeInside === "function" && drawerBody) {
      global.SMBCharts.disposeInside(drawerBody);
    }
  }

  async function openBuilder(ctx) {
    const API = global.SMBAPI;
    const R = global.SMBModuleRenderer;
    const myBuilderToken = String(++activeBuilderSeq);
    const panel = document.querySelector("#ck-drawer .drawer-panel");
    if (panel) panel.classList.add("wide");

    const drawerTitle = document.getElementById("drawer-title");
    const drawerBody = document.getElementById("drawer-body");
    const drawer = document.getElementById("ck-drawer");
    drawerBody.dataset.builderToken = myBuilderToken;
    drawerTitle.textContent = ctx.editSlug ? "编辑自定义经营模块" : "自定义经营模块工作台";
    disposeDrawerCharts(drawerBody);
    drawerBody.replaceChildren(el("div", "loading-box", "正在加载当前岗位可用的数据积木目录…"));
    drawer.classList.remove("hidden");
    drawer.setAttribute("aria-hidden", "false");

    function isBuilderActive() {
      return (
        drawerBody.dataset.builderToken === myBuilderToken &&
        !drawer.classList.contains("hidden")
      );
    }

    let catalogResp;
    let listResp;
    let editingMod = null;
    let editingRevs = [];
    try {
      const reqs = [
        API.get("/api/workbench/modules/catalog"),
        API.get("/api/workbench/modules", { include_archived: ctx.canPublish ? 1 : 0 }),
      ];
      if (ctx.editSlug) reqs.push(API.get(`/api/workbench/modules/${encodeURIComponent(ctx.editSlug)}`));
      const results = await Promise.all(reqs);
      if (!isBuilderActive()) return;
      catalogResp = results[0];
      listResp = results[1];
      if (results[2]) {
        editingMod = results[2];
        editingRevs = results[2].revisions || [];
      }
    } catch (err) {
      if (!isBuilderActive()) return;
      drawerBody.replaceChildren(el("p", "neg", `无法打开模块工作台：${err.message || err}`));
      return;
    }

    const datasets = catalogResp.datasets || [];
    const caps = catalogResp.capabilities || {};
    const catalogMap = new Map(datasets.map((d) => [d.dataset_id, d]));

    let aiReqSeq = 0;

    const draftState = {
      activeSubTab: ctx.initialTab || (ctx.editSlug ? "compose" : "ai"),
      editSlug: editingMod ? editingMod.module.slug : null,
      specVersion: editingMod ? editingMod.module.spec_version : 1,
      title: editingMod ? editingMod.spec.title : "我的经营巡检看板",
      subtitle: editingMod ? editingMod.spec.subtitle || "" : "挑好可信数据积木，实时预览后一键挂到菜单栏",
      icon: editingMod ? editingMod.spec.icon || "layers" : "layers",
      menu_group: editingMod ? editingMod.spec.menu_group || "custom" : "custom",
      pinned: editingMod ? Boolean(editingMod.module.pinned) : false,
      visibility_scope: editingMod ? editingMod.module.visibility_scope || "private_owner" : "private_owner",
      allowed_roles: editingMod ? [...(editingMod.module.allowed_roles || [])] : ["boss"],
      sections: cloneSectionsFromSpec(editingMod ? editingMod.spec : null, datasets),
      previewResult: null,
      statusMessage: "",
      statusTone: "info",
      manualDirty: false,
      busy: false,
      // WO-47 AI 对话定制状态
      aiPrompt: "",
      aiLoading: false,
      aiResult: null,
      pendingAiResult: null,
      aiClarifyAnswers: {},
      aiVisibilityHint: "",
      redactedPrompt: "",
    };

    function markManualDirty() {
      draftState.manualDirty = true;
      if (!draftState.aiResult) {
        draftState.redactedPrompt = "";
      }
    }

    function applyCompiledSpecToDraft(res) {
      if (!res || !res.spec) return;
      const spec = res.spec;
      draftState.title = spec.title || draftState.title;
      draftState.subtitle = spec.subtitle || "";
      draftState.icon = spec.icon || draftState.icon || "layers";
      draftState.menu_group = spec.menu_group || "custom";
      // 最小权限（Opus 5.5 P1-3 + R2 P2-7）：新建不自动钉选主栏；编辑已有已钉选模块保留其原钉选态
      if (!draftState.editSlug) {
        draftState.pinned = false;
      }
      draftState.sections = cloneSectionsFromSpec(spec, datasets);
      if (res.suggested_visibility_scope === "role_shared" && Array.isArray(res.suggested_roles) && res.suggested_roles.length) {
        const names = res.suggested_roles.map((r) => ROLE_LABELS[r] || r).join("、");
        draftState.aiVisibilityHint = `AI 建议开放给：${names}（默认仍保持「仅自己可见」，如需共享请在下方手动勾选）。`;
      } else {
        draftState.aiVisibilityHint = "";
      }
      if (res.sanitization_summary && typeof res.sanitization_summary.redacted_prompt === "string") {
        draftState.redactedPrompt = res.sanitization_summary.redacted_prompt;
      }
      if (res.envelope) {
        draftState.previewResult = {
          envelope: res.envelope,
          readiness_warnings: res.readiness_warnings || [],
        };
      }
      draftState.manualDirty = false;
      draftState.pendingAiResult = null;
    }

    function buildSpecPayload() {
      let runningIdx = 0;
      const normalizedSections = (draftState.sections || [])
        .map((sec, si) => ({
          id: (sec.id || `sec_${si + 1}`).trim() || `sec_${si + 1}`,
          title: (sec.title || "模块内容").trim() || "模块内容",
          widgets: (sec.widgets || []).map((w) => {
            runningIdx += 1;
            return {
              id: w.id || `w_${runningIdx}`,
              widget_type: w.widget_type,
              title: (w.title || "未命名卡片").trim(),
              dataset_id: w.dataset_id,
              params: w.params || {},
              layout: {
                pc_cols: Number((w.layout && w.layout.pc_cols) || 6) === 12 ? 12 : 6,
                mobile_priority: Math.min(5, runningIdx),
                mobile_default_rows: Number((w.layout && w.layout.mobile_default_rows) || 8),
              },
            };
          }),
        }))
        .filter((s) => s.widgets.length > 0);

      return {
        schema_version: "1.0",
        title: (draftState.title || "").trim() || "自定义模块",
        subtitle: (draftState.subtitle || "").trim(),
        icon: draftState.icon || "layers",
        menu_group: draftState.menu_group,
        pinned: Boolean(draftState.pinned && caps.can_publish),
        default_filters: { preset: "default", enabled: ["period", "dim", "category"] },
        sections: normalizedSections,
      };
    }

    async function runAiCompose(useClarifications) {
      if (draftState.aiLoading) return;
      const promptText = (draftState.aiPrompt || "").trim();
      if (promptText.length < 2) {
        draftState.statusMessage = "请先用一句话描述你想看的经营指标或看板（至少 2 个字）。";
        draftState.statusTone = "err";
        renderBody();
        return;
      }
      const myReq = ++aiReqSeq;
      draftState.aiLoading = true;
      draftState.statusMessage = "正在本地脱敏已知实体与常见敏感数字，并按白名单数据积木生成真实预览…";
      draftState.statusTone = "info";
      renderBody();
      try {
        const body = {
          prompt: promptText,
          clarifications: useClarifications ? draftState.aiClarifyAnswers : {},
          base_slug: draftState.editSlug || null,
        };
        const res = await API.post(`/api/workbench/modules/compose${buildFilterQuery(ctx.filters)}`, body);
        if (!isBuilderActive() || myReq !== aiReqSeq) return;
        draftState.aiResult = res;
        if (res.mode === "compose") {
          draftState.aiClarifyAnswers = {};
          // 若用户在等待期间切到手工积木页并改动了草稿，绝不静默覆盖，改为由用户点“应用到草稿”
          if (draftState.manualDirty || draftState.activeSubTab !== "ai") {
            draftState.pendingAiResult = res;
            draftState.statusMessage = "AI 方案已生成就绪（检测到你正在手工调整草稿，未自动覆盖，可点下方按钮手动应用）。";
            draftState.statusTone = "info";
          } else {
            applyCompiledSpecToDraft(res);
            const warnTxt =
              res.readiness_warnings && res.readiness_warnings.length
                ? `（提示：${res.readiness_warnings.join("；")}）`
                : "";
            draftState.statusMessage = `已生成并通过全部 6 道安全门禁${warnTxt}，请核对下方真实数据预览后决定是否上架：`;
            draftState.statusTone = "ok";
          }
        } else if (res.mode === "clarify") {
          draftState.aiClarifyAnswers = {};
          (res.questions || []).forEach((q) => {
            if (q.options && q.options.length) draftState.aiClarifyAnswers[q.id] = q.options[0];
          });
          draftState.statusMessage = "为了拼得更准，请先点选下方 1～2 个小问题：";
          draftState.statusTone = "info";
        } else {
          draftState.statusMessage = res.explanation || "当前需求超出底座已接入数据范围，请参考下方可用积木。";
          draftState.statusTone = "err";
        }
      } catch (err) {
        if (!isBuilderActive() || myReq !== aiReqSeq) return;
        draftState.statusMessage = `AI 对话组页暂未完成：${err.message || err}`;
        draftState.statusTone = "err";
      } finally {
        if (myReq === aiReqSeq) {
          draftState.aiLoading = false;
        }
      }
      if (isBuilderActive() && myReq === aiReqSeq) renderBody();
    }

    async function saveDraftModule() {
      let saved;
      if (draftState.editSlug) {
        saved = await API.put(
          `/api/workbench/modules/${encodeURIComponent(draftState.editSlug)}`,
          {
            spec: buildSpecPayload(),
            expected_version: draftState.specVersion,
            source_prompt: draftState.redactedPrompt || "",
          },
          { "If-Match": String(draftState.specVersion) }
        );
      } else {
        saved = await API.post("/api/workbench/modules", {
          spec: buildSpecPayload(),
          source_prompt: draftState.redactedPrompt || "",
        });
      }
      draftState.editSlug = saved.module.slug;
      draftState.specVersion = saved.module.spec_version;
      draftState.manualDirty = false;
      return saved;
    }

    async function saveAndPublishModule() {
      let pub;
      if (draftState.editSlug) {
        const slug = draftState.editSlug;
        const ver = draftState.specVersion;
        pub = await API.post(
          `/api/workbench/modules/${encodeURIComponent(slug)}/publish`,
          {
            spec: buildSpecPayload(),
            source_prompt: draftState.redactedPrompt || "",
            expected_version: ver,
            visibility_scope: draftState.visibility_scope,
            allowed_roles:
              draftState.visibility_scope === "role_shared" ? draftState.allowed_roles : null,
            pinned: draftState.pinned,
          },
          { "If-Match": String(ver) }
        );
      } else {
        const saved = await saveDraftModule();
        const slug = saved.module.slug;
        const ver = saved.module.spec_version;
        pub = await API.post(
          `/api/workbench/modules/${encodeURIComponent(slug)}/publish`,
          {
            expected_version: ver,
            visibility_scope: draftState.visibility_scope,
            allowed_roles:
              draftState.visibility_scope === "role_shared" ? draftState.allowed_roles : null,
            pinned: draftState.pinned,
          },
          { "If-Match": String(ver) }
        );
      }
      draftState.editSlug = pub.module.slug;
      draftState.specVersion = pub.module.spec_version;
      draftState.manualDirty = false;
      await ctx.onModulesChanged(pub.module.slug, true);
      ctx.closeDrawer();
    }

    function appendVisibilityControls(container) {
      const effRoles = computeEffectiveRoles(draftState.sections, catalogMap);
      draftState.allowed_roles = draftState.allowed_roles.filter((r) => effRoles.includes(r));
      if (!draftState.allowed_roles.length && effRoles.length) {
        draftState.allowed_roles = [effRoles[0]];
      }

      container.appendChild(
        el(
          "div",
          "mb-hint",
          `系统按所选数据敏感度自动算出最高可开放岗位：${effRoles.map((r) => ROLE_LABELS[r] || r).join("、") || "无"}`
        )
      );
      if (draftState.aiVisibilityHint) {
        container.appendChild(el("div", "mb-hint", draftState.aiVisibilityHint));
      }

      if (caps.can_publish) {
        const scopeRow = el("div", "mb-scope-row");
        [
          ["private_owner", "仅自己可见（私有专题）"],
          ["role_shared", "按岗位共享上架"],
        ].forEach(([val, lbl]) => {
          const lab = el("label", "mb-radio");
          const inp = document.createElement("input");
          inp.type = "radio";
          inp.name = `mb-vscope-${draftState.activeSubTab}`;
          inp.value = val;
          inp.checked = draftState.visibility_scope === val;
          inp.addEventListener("change", () => {
            draftState.visibility_scope = val;
            renderBody();
          });
          lab.appendChild(inp);
          lab.appendChild(document.createTextNode(lbl));
          scopeRow.appendChild(lab);
        });
        container.appendChild(scopeRow);

        if (draftState.visibility_scope === "role_shared") {
          const roleRow = el("div", "mb-roles-row");
          effRoles.forEach((role) => {
            const lab = el("label", "mb-check");
            const cb = document.createElement("input");
            cb.type = "checkbox";
            cb.checked = draftState.allowed_roles.includes(role);
            cb.addEventListener("change", () => {
              if (cb.checked) {
                if (!draftState.allowed_roles.includes(role)) draftState.allowed_roles.push(role);
              } else {
                draftState.allowed_roles = draftState.allowed_roles.filter((r) => r !== role);
              }
            });
            lab.appendChild(cb);
            lab.appendChild(document.createTextNode(ROLE_LABELS[role] || role));
            roleRow.appendChild(lab);
          });
          container.appendChild(roleRow);
        }

        const pinLab = el("label", "mb-check mb-pin-check");
        const pinCb = document.createElement("input");
        pinCb.type = "checkbox";
        pinCb.checked = draftState.pinned;
        pinCb.addEventListener("change", () => {
          draftState.pinned = pinCb.checked;
        });
        pinLab.appendChild(pinCb);
        pinLab.appendChild(
          document.createTextNode(`钉选到导航主栏（最多 ${caps.max_pinned || 2} 个，其余收纳在「★ 我的模块」下拉）`)
        );
        container.appendChild(pinLab);
      } else {
        container.appendChild(
          el("div", "mb-hint", "当前岗位可保存为个人私有草稿；如需共享给全公司或钉选菜单，请由老板/管理员发布。")
        );
      }
    }

    function renderBody(renderOpts) {
      if (!isBuilderActive()) return;
      const opts = renderOpts || {};
      const prevScrollTop = drawerBody.scrollTop || 0;
      disposeDrawerCharts(drawerBody);
      const root = el("div", "mb-root");

      // 顶部 3 标签切换条：AI 对话定制 / 积木手工拼装 / 已建模块管理
      const tabs = el("div", "mb-tabs");

      const btnAi = el(
        "button",
        `mb-tab ${draftState.activeSubTab === "ai" ? "on" : ""}`,
        draftState.editSlug ? "✨ AI 对话微调" : "✨ AI 对话定制"
      );
      btnAi.type = "button";
      btnAi.dataset.subtab = "ai";
      btnAi.addEventListener("click", () => {
        draftState.activeSubTab = "ai";
        renderBody({ resetScroll: true });
      });
      tabs.appendChild(btnAi);

      const btnCompose = el(
        "button",
        `mb-tab ${draftState.activeSubTab === "compose" ? "on" : ""}`,
        draftState.editSlug ? "🧱 编辑模块积木" : "🧱 积木手工拼装"
      );
      btnCompose.type = "button";
      btnCompose.dataset.subtab = "compose";
      btnCompose.addEventListener("click", () => {
        draftState.activeSubTab = "compose";
        renderBody({ resetScroll: true });
      });
      tabs.appendChild(btnCompose);

      const btnManage = el(
        "button",
        `mb-tab ${draftState.activeSubTab === "manage" ? "on" : ""}`,
        `⚙ 已建模块管理 (${(listResp.modules || []).length})`
      );
      btnManage.type = "button";
      btnManage.dataset.subtab = "manage";
      btnManage.addEventListener("click", () => {
        draftState.activeSubTab = "manage";
        renderBody({ resetScroll: true });
      });
      tabs.appendChild(btnManage);
      root.appendChild(tabs);

      if (draftState.statusMessage) {
        const msg = el("div", `mb-banner mb-${draftState.statusTone}`, draftState.statusMessage);
        root.appendChild(msg);
      }

      if (draftState.pendingAiResult) {
        const pBar = el("div", "mb-banner mb-info");
        pBar.appendChild(el("span", "", "有一份刚生成的 AI 方案尚未覆盖当前手工草稿："));
        const applyBtn = el("button", "btn-mini", "应用到当前草稿");
        applyBtn.type = "button";
        applyBtn.style.marginLeft = "8px";
        applyBtn.addEventListener("click", () => {
          applyCompiledSpecToDraft(draftState.pendingAiResult);
          draftState.statusMessage = "已应用 AI 方案并同步真实预览，请核对后上架。";
          draftState.statusTone = "ok";
          renderBody({ scrollToPreview: true });
        });
        pBar.appendChild(applyBtn);
        root.appendChild(pBar);
      }

      if (draftState.activeSubTab === "ai") {
        renderAiTab(root);
      } else if (draftState.activeSubTab === "manage") {
        renderManageTab(root);
      } else {
        renderComposeTab(root);
      }

      drawerBody.replaceChildren(root);

      const showPreview =
        (draftState.activeSubTab === "compose" && draftState.previewResult) ||
        (draftState.activeSubTab === "ai" &&
          draftState.aiResult &&
          draftState.aiResult.mode === "compose" &&
          draftState.previewResult &&
          !draftState.pendingAiResult);
      if (showPreview) {
        const pvBox = root.querySelector("#mb-live-preview");
        if (pvBox && R) {
          R.renderModuleEnvelope(pvBox, draftState.previewResult.envelope, { previewMode: true });
        }
      }

      if (opts.scrollToPreview && showPreview) {
        const pvTarget = root.querySelector(".mb-preview-box") || root.querySelector("#mb-live-preview");
        if (pvTarget && typeof pvTarget.scrollIntoView === "function") {
          const doScroll = () => pvTarget.scrollIntoView({ behavior: "smooth", block: "start" });
          if (typeof global.requestAnimationFrame === "function") {
            global.requestAnimationFrame(doScroll);
          } else {
            doScroll();
          }
        }
      } else if (opts.resetScroll) {
        drawerBody.scrollTop = 0;
      } else {
        drawerBody.scrollTop = prevScrollTop;
      }
    }

    function renderAiTab(root) {
      const hero = el("div", "mb-ai-hero");
      hero.appendChild(
        el(
          "p",
          "mb-ai-lead",
          draftState.editSlug
            ? `正在基于模块「${draftState.title}」做 AI 增量微调：用大白话说出你想增减的卡片或图表即可。`
            : "用一句话说出你想看的经营看板，系统只在可信数据积木里组页，绝不让 AI 瞎算数字。"
        )
      );
      hero.appendChild(
        el(
          "p",
          "mb-ai-sub",
          "隐私防线：提问里的已知客户/商品/员工/单号及常见格式的手机号与金额会先在本地脱敏替换，且绝不发送业务明细行；预览核对后再写入菜单。"
        )
      );

      const chips = buildStarterChips(catalogMap, Boolean(draftState.editSlug));
      if (chips.length) {
        const chipBar = el("div", "mb-chips");
        chips.forEach((txt) => {
          const cBtn = el("button", "mb-chip", txt);
          cBtn.type = "button";
          cBtn.disabled = draftState.aiLoading;
          cBtn.addEventListener("click", () => {
            if (draftState.aiLoading) return;
            draftState.aiPrompt = txt;
            const ta = document.getElementById("mb-ai-prompt");
            if (ta) ta.value = txt;
          });
          chipBar.appendChild(cBtn);
        });
        hero.appendChild(chipBar);
      }

      const ta = document.createElement("textarea");
      ta.id = "mb-ai-prompt";
      ta.className = "mb-ai-textarea";
      ta.maxLength = 500;
      ta.disabled = draftState.aiLoading;
      ta.placeholder = draftState.editSlug
        ? "例如：再增加一张沉默与下滑门店预警明细表，或者删掉热力图…"
        : "例如：帮我做一个重点门店沉默预警和每日销售走势看板，方便每周一开会看…";
      ta.value = draftState.aiPrompt;
      ta.addEventListener("input", () => {
        draftState.aiPrompt = ta.value;
      });
      hero.appendChild(ta);

      const actRow = el("div", "mb-actions");
      const btnGo = el(
        "button",
        "btn-primary",
        draftState.aiLoading ? "正在脱敏并生成预览…" : "✨ AI 生成预览（零写库）"
      );
      btnGo.id = "mb-btn-ai-compose";
      btnGo.type = "button";
      btnGo.disabled = draftState.aiLoading || draftState.busy;
      btnGo.addEventListener("click", () => {
        if (draftState.busy || draftState.aiLoading) return;
        runAiCompose(false);
      });
      actRow.appendChild(btnGo);

      const btnManual = el("button", "btn-ghost", "改用积木手工拼装");
      btnManual.type = "button";
      btnManual.addEventListener("click", () => {
        draftState.activeSubTab = "compose";
        renderBody();
      });
      actRow.appendChild(btnManual);
      hero.appendChild(actRow);
      root.appendChild(hero);

      const aiRes = draftState.aiResult;
      if (!aiRes) return;

      // 隐私脱敏与引擎徽章栏
      const metaCard = el("div", "mb-card");
      const metaRow = el("div", "mb-ai-meta");
      metaRow.appendChild(
        el(
          "span",
          `pill ${aiRes.engine === "llm_verified" ? "p-g" : "p-b"}`,
          aiRes.engine === "llm_verified" ? "AI 编排 · 6道门禁已验" : "本地确定性规则组页"
        )
      );
      const san = aiRes.sanitization_summary || {};
      const entCnt = Number(san.entities_masked || 0);
      const patCnt = Number(san.patterns_masked || 0);
      metaRow.appendChild(
        el(
          "span",
          `pill ${entCnt + patCnt > 0 ? "p-g" : "p-n"}`,
          entCnt + patCnt > 0
            ? `隐私保护：本地已脱敏 ${entCnt} 处已知实体 / ${patCnt} 处敏感数字`
            : "隐私保护：零业务明细行出网"
        )
      );
      metaCard.appendChild(metaRow);
      if (aiRes.explanation) {
        metaCard.appendChild(el("div", "mb-ai-lead", aiRes.explanation));
      }
      if (aiRes.fallback_notice) {
        metaCard.appendChild(el("div", "mb-hint", aiRes.fallback_notice));
      }
      root.appendChild(metaCard);

      // 分支 1：引导澄清（1~2 道选择题）
      if (aiRes.mode === "clarify") {
        const cBox = el("div", "mb-clarify-box");
        cBox.appendChild(el("h4", "mb-sec-hd", "请选一下你最关注的重点，选完马上出真实预览"));
        (aiRes.questions || []).forEach((q) => {
          const qCard = el("div", "mb-clarify-q");
          qCard.appendChild(el("div", "mb-clarify-q-title", q.question));
          const optsRow = el("div", "mb-clarify-opts");
          (q.options || []).forEach((opt) => {
            const active = draftState.aiClarifyAnswers[q.id] === opt;
            const oBtn = el("button", `mb-clarify-opt ${active ? "on" : ""}`, opt);
            oBtn.type = "button";
            oBtn.disabled = draftState.aiLoading;
            oBtn.dataset.qid = q.id;
            oBtn.addEventListener("click", () => {
              if (draftState.aiLoading) return;
              draftState.aiClarifyAnswers[q.id] = opt;
              renderBody();
            });
            optsRow.appendChild(oBtn);
          });
          qCard.appendChild(optsRow);
          cBox.appendChild(qCard);
        });
        const submitClarify = el(
          "button",
          "btn-primary",
          draftState.aiLoading ? "正在生成…" : "按已选项生成真实预览"
        );
        submitClarify.id = "mb-btn-ai-clarify-submit";
        submitClarify.type = "button";
        submitClarify.disabled = draftState.aiLoading;
        submitClarify.addEventListener("click", () => runAiCompose(true));
        cBox.appendChild(submitClarify);
        root.appendChild(cBox);
        return;
      }

      // 分支 2：超范围不支持
      if (aiRes.mode === "unsupported") {
        const uBox = el("div", "mb-unsupported-box");
        uBox.appendChild(el("h4", "mb-sec-hd", "当前数据底座暂不包含该项数据"));
        uBox.appendChild(
          el(
            "div",
            "mb-hint",
            "为了保证每一条数字都有真实单据可核对，我们不会凭空估算未接入数据。你可以直接挑选下方已有积木："
          )
        );
        const sug = aiRes.suggested_datasets || [];
        if (sug.length) {
          const sugBar = el("div", "mb-chips");
          sug.forEach((ds) => {
            const btn = el("button", "mb-chip", `[${ds.group || ds.category_group || "数据"}] ${ds.title}`);
            btn.type = "button";
            btn.disabled = draftState.aiLoading;
            btn.addEventListener("click", () => {
              if (draftState.aiLoading) return;
              draftState.aiPrompt = `帮我做一个「${ds.title}」分析看板`;
              runAiCompose(false);
            });
            sugBar.appendChild(btn);
          });
          uBox.appendChild(sugBar);
        }
        root.appendChild(uBox);
        return;
      }

      // 分支 3：已生成可验证的真实预览 + 一键上架/微调
      if (aiRes.mode === "compose" && draftState.previewResult && !draftState.pendingAiResult) {
        const pubCard = el("div", "mb-card");
        pubCard.appendChild(el("h4", "mb-sec-hd", "核对菜单名称与权限，满意后一键上架"));

        const formGrid = el("div", "mb-form-grid");
        const titleLabel = el("label", "mb-field", "菜单标题");
        const titleInput = document.createElement("input");
        titleInput.id = "mb-ai-title";
        titleInput.type = "text";
        titleInput.maxLength = 60;
        titleInput.value = draftState.title;
        titleInput.addEventListener("input", () => {
          draftState.title = titleInput.value;
        });
        titleLabel.appendChild(titleInput);
        formGrid.appendChild(titleLabel);

        const groupLabel = el("label", "mb-field", "菜单分组");
        const groupSel = document.createElement("select");
        Object.entries(MENU_GROUP_LABELS).forEach(([k, v]) => {
          const o = document.createElement("option");
          o.value = k;
          o.textContent = v;
          if (k === draftState.menu_group) o.selected = true;
          groupSel.appendChild(o);
        });
        groupSel.addEventListener("change", () => {
          draftState.menu_group = groupSel.value;
        });
        groupLabel.appendChild(groupSel);
        formGrid.appendChild(groupLabel);
        pubCard.appendChild(formGrid);

        appendVisibilityControls(pubCard);

        const actBar = el("div", "mb-actions");
        if (caps.can_publish) {
          const btnPublish = el("button", "btn-primary", "确认上架到菜单栏");
          btnPublish.id = "mb-btn-ai-publish";
          btnPublish.type = "button";
          btnPublish.disabled = draftState.aiLoading || draftState.busy;
          btnPublish.addEventListener("click", async () => {
            if (draftState.busy || draftState.aiLoading) return;
            draftState.busy = true;
            btnPublish.disabled = true;
            try {
              await saveAndPublishModule();
            } catch (err) {
              if (!isBuilderActive()) return;
              draftState.statusMessage = `上架失败：${err.message || err}`;
              draftState.statusTone = "err";
            } finally {
              draftState.busy = false;
              if (isBuilderActive()) renderBody();
            }
          });
          actBar.appendChild(btnPublish);
        }

        const btnDraft = el("button", "btn-ghost", draftState.editSlug ? "保存修改" : "保存为私有草稿");
        btnDraft.id = "mb-btn-ai-save-draft";
        btnDraft.type = "button";
        btnDraft.disabled = draftState.aiLoading || draftState.busy;
        btnDraft.addEventListener("click", async () => {
          if (draftState.busy || draftState.aiLoading) return;
          draftState.busy = true;
          btnDraft.disabled = true;
          try {
            const saved = await saveDraftModule();
            if (!isBuilderActive()) return;
            draftState.statusMessage = `已保存模块「${saved.module.title}」（v${saved.module.spec_version}）`;
            draftState.statusTone = "ok";
            await ctx.onModulesChanged(saved.module.slug);
            listResp = await API.get("/api/workbench/modules", { include_archived: ctx.canPublish ? 1 : 0 });
          } catch (err) {
            if (!isBuilderActive()) return;
            draftState.statusMessage = `保存失败：${err.message || err}`;
            draftState.statusTone = "err";
          } finally {
            draftState.busy = false;
          }
          if (isBuilderActive()) renderBody();
        });
        actBar.appendChild(btnDraft);

        const btnTweak = el("button", "btn-ghost", "🧱 转到积木微调");
        btnTweak.type = "button";
        btnTweak.addEventListener("click", () => {
          draftState.activeSubTab = "compose";
          renderBody();
        });
        actBar.appendChild(btnTweak);

        pubCard.appendChild(actBar);
        root.appendChild(pubCard);

        const pvWrap = el("div", "mb-preview-box");
        pvWrap.appendChild(el("h4", "mb-sec-hd", "实时真实数据预览（未上架，关闭即不落库）"));
        const pvHost = el("div");
        pvHost.id = "mb-live-preview";
        pvWrap.appendChild(pvHost);
        root.appendChild(pvWrap);
      }
    }

    function renderComposeTab(root) {
      // 1. 基本信息
      const infoCard = el("div", "mb-card");
      infoCard.appendChild(el("h4", "mb-sec-hd", "1. 菜单名称与位置"));
      const formGrid = el("div", "mb-form-grid");

      const titleLabel = el("label", "mb-field", "菜单标题");
      const titleInput = document.createElement("input");
      titleInput.type = "text";
      titleInput.maxLength = 60;
      titleInput.value = draftState.title;
      titleInput.addEventListener("input", () => {
        draftState.title = titleInput.value;
        markManualDirty();
      });
      titleLabel.appendChild(titleInput);
      formGrid.appendChild(titleLabel);

      const groupLabel = el("label", "mb-field", "菜单分组");
      const groupSel = document.createElement("select");
      Object.entries(MENU_GROUP_LABELS).forEach(([k, v]) => {
        const o = document.createElement("option");
        o.value = k;
        o.textContent = v;
        if (k === draftState.menu_group) o.selected = true;
        groupSel.appendChild(o);
      });
      groupSel.addEventListener("change", () => {
        draftState.menu_group = groupSel.value;
        markManualDirty();
      });
      groupLabel.appendChild(groupSel);
      formGrid.appendChild(groupLabel);

      const subLabel = el("label", "mb-field mb-span-2", "一句话说明（可选）");
      const subInput = document.createElement("input");
      subInput.type = "text";
      subInput.maxLength = 140;
      subInput.value = draftState.subtitle;
      subInput.addEventListener("input", () => {
        draftState.subtitle = subInput.value;
        markManualDirty();
      });
      subLabel.appendChild(subInput);
      formGrid.appendChild(subLabel);

      infoCard.appendChild(formGrid);
      root.appendChild(infoCard);

      // 2. 挑积木（最多 8 块，完整保留多分节结构）
      const flatWidgets = flattenWidgetsWithSection(draftState.sections);
      const widCard = el("div", "mb-card");
      const widHd = el("div", "mb-card-hd");
      widHd.appendChild(el("h4", "mb-sec-hd", `2. 选择可信数据积木（${flatWidgets.length}/8）`));
      const addRow = el("div", "mb-add-row");
      const dsSel = document.createElement("select");
      const usedDsIds = new Set(flatWidgets.map((entry) => entry.widget.dataset_id));
      const orderedDatasets = [...datasets].sort((a, b) => Number(Boolean(b.ready)) - Number(Boolean(a.ready)));
      let defaultSelectedDs = null;
      orderedDatasets.forEach((ds) => {
        const o = document.createElement("option");
        o.value = ds.dataset_id;
        o.textContent = `[${ds.category_group}] ${ds.title}${ds.ready ? "" : "（缺明细表，待补导）"}`;
        if (!defaultSelectedDs && ds.ready && !usedDsIds.has(ds.dataset_id)) {
          defaultSelectedDs = ds.dataset_id;
          o.selected = true;
        }
        dsSel.appendChild(o);
      });
      const btnAdd = el("button", "btn-ghost", "＋ 添加积木");
      btnAdd.type = "button";
      btnAdd.disabled = flatWidgets.length >= 8 || !datasets.length;
      btnAdd.addEventListener("click", () => {
        const ds = catalogMap.get(dsSel.value);
        if (!ds || flatWidgets.length >= 8) return;
        if (!draftState.sections.length) {
          draftState.sections.push({ id: "sec_custom", title: "模块内容", widgets: [] });
        }
        const targetSec = draftState.sections[draftState.sections.length - 1];
        targetSec.widgets.push(makeDefaultWidget(ds, flatWidgets.length));
        draftState.previewResult = null;
        markManualDirty();
        renderBody();
      });
      addRow.appendChild(dsSel);
      addRow.appendChild(btnAdd);
      widHd.appendChild(addRow);
      widCard.appendChild(widHd);

      const widList = el("div", "mb-widget-list");
      flatWidgets.forEach((entry, flatIdx) => {
        const { sec, secIndex, widget: w, widgetIndex } = entry;
        const ds = catalogMap.get(w.dataset_id);
        const row = el("div", "mb-widget-row");

        const top = el("div", "mb-widget-top");
        const badgeWrap = el("div", "mb-row-ctrl");
        badgeWrap.appendChild(el("span", "pill p-b", `#${flatIdx + 1} ${ds ? ds.category_group : w.dataset_id}`));
        if (draftState.sections.length > 1) {
          badgeWrap.appendChild(el("span", "mb-section-tag", sec.title));
        }
        top.appendChild(badgeWrap);

        const ctrl = el("div", "mb-row-ctrl");
        if (flatIdx > 0) {
          const up = el("button", "btn-mini", "↑");
          up.type = "button";
          up.addEventListener("click", () => {
            const prev = flatWidgets[flatIdx - 1];
            const tmp = prev.sec.widgets[prev.widgetIndex];
            prev.sec.widgets[prev.widgetIndex] = sec.widgets[widgetIndex];
            sec.widgets[widgetIndex] = tmp;
            markManualDirty();
            renderBody();
          });
          ctrl.appendChild(up);
        }
        if (flatIdx < flatWidgets.length - 1) {
          const dn = el("button", "btn-mini", "↓");
          dn.type = "button";
          dn.addEventListener("click", () => {
            const next = flatWidgets[flatIdx + 1];
            const tmp = next.sec.widgets[next.widgetIndex];
            next.sec.widgets[next.widgetIndex] = sec.widgets[widgetIndex];
            sec.widgets[widgetIndex] = tmp;
            markManualDirty();
            renderBody();
          });
          ctrl.appendChild(dn);
        }
        const rm = el("button", "btn-mini neg", "删除");
        rm.type = "button";
        rm.disabled = flatWidgets.length <= 1;
        rm.addEventListener("click", () => {
          sec.widgets.splice(widgetIndex, 1);
          if (sec.widgets.length === 0 && draftState.sections.length > 1) {
            draftState.sections.splice(secIndex, 1);
          }
          draftState.previewResult = null;
          markManualDirty();
          renderBody();
        });
        ctrl.appendChild(rm);
        top.appendChild(ctrl);
        row.appendChild(top);

        const fields = el("div", "mb-widget-fields");
        const tIn = document.createElement("input");
        tIn.type = "text";
        tIn.maxLength = 60;
        tIn.value = w.title;
        tIn.placeholder = "卡片标题";
        tIn.addEventListener("input", () => {
          w.title = tIn.value;
          markManualDirty();
        });
        fields.appendChild(tIn);

        const wtSel = document.createElement("select");
        const supported = ds ? ds.supported_widgets || [] : [w.widget_type];
        supported.forEach((wt) => {
          const o = document.createElement("option");
          o.value = wt;
          o.textContent = WIDGET_LABELS[wt] || wt;
          if (wt === w.widget_type) o.selected = true;
          wtSel.appendChild(o);
        });
        wtSel.addEventListener("change", () => {
          w.widget_type = wtSel.value;
          draftState.previewResult = null;
          markManualDirty();
        });
        fields.appendChild(wtSel);

        const colSel = document.createElement("select");
        [
          [6, "半宽 (1/2屏)"],
          [12, "全宽 (整行)"],
        ].forEach(([val, lbl]) => {
          const o = document.createElement("option");
          o.value = String(val);
          o.textContent = lbl;
          if (Number((w.layout && w.layout.pc_cols) || 6) === val) o.selected = true;
          colSel.appendChild(o);
        });
        colSel.addEventListener("change", () => {
          w.layout = Object.assign({}, w.layout || {}, { pc_cols: Number(colSel.value) });
          markManualDirty();
        });
        fields.appendChild(colSel);

        row.appendChild(fields);
        widList.appendChild(row);
      });
      widCard.appendChild(widList);
      root.appendChild(widCard);

      // 3. 权限范围与上架设置
      const pubCard = el("div", "mb-card");
      pubCard.appendChild(el("h4", "mb-sec-hd", "3. 权限范围与菜单发布"));
      appendVisibilityControls(pubCard);
      root.appendChild(pubCard);

      // 4. 操作按钮栏
      const actBar = el("div", "mb-actions");
      const btnPreview = el("button", "btn-ghost", "实时预览效果（零写库）");
      btnPreview.type = "button";
      btnPreview.disabled = draftState.busy;
      btnPreview.addEventListener("click", async () => {
        if (draftState.busy) return;
        draftState.busy = true;
        draftState.statusMessage = "正在按真实数据沙盒试跑预览…";
        draftState.statusTone = "info";
        renderBody();
        let shouldScroll = false;
        try {
          const res = await API.post(
            `/api/workbench/modules/preview${buildFilterQuery(ctx.filters)}`,
            {
              spec: buildSpecPayload(),
              visibility_scope: caps.can_publish ? draftState.visibility_scope : "private_owner",
              allowed_roles:
                caps.can_publish && draftState.visibility_scope === "role_shared"
                  ? draftState.allowed_roles
                  : null,
            }
          );
          if (!isBuilderActive()) return;
          draftState.previewResult = res;
          draftState.statusMessage =
            res.readiness_warnings && res.readiness_warnings.length
              ? `预览完成（提示：${res.readiness_warnings.join("；")}）`
              : "预览通过全部 6 道安全门禁，已自动定位至下方真实数据预览：";
          draftState.statusTone = "ok";
          shouldScroll = Boolean(draftState.previewResult);
        } catch (err) {
          if (!isBuilderActive()) return;
          draftState.previewResult = null;
          draftState.statusMessage = `编译预览未通过：${err.message || err}`;
          draftState.statusTone = "err";
        } finally {
          draftState.busy = false;
          if (isBuilderActive()) renderBody({ scrollToPreview: shouldScroll });
        }
      });
      actBar.appendChild(btnPreview);

      const btnSaveDraft = el("button", "btn-ghost", draftState.editSlug ? "保存修改" : "保存为私有草稿");
      btnSaveDraft.type = "button";
      btnSaveDraft.disabled = draftState.busy;
      btnSaveDraft.addEventListener("click", async () => {
        if (draftState.busy) return;
        draftState.busy = true;
        renderBody();
        try {
          const saved = await saveDraftModule();
          if (!isBuilderActive()) return;
          draftState.statusMessage = `已保存模块「${saved.module.title}」（v${saved.module.spec_version}）`;
          draftState.statusTone = "ok";
          await ctx.onModulesChanged(saved.module.slug);
          listResp = await API.get("/api/workbench/modules", { include_archived: ctx.canPublish ? 1 : 0 });
        } catch (err) {
          if (!isBuilderActive()) return;
          draftState.statusMessage = `保存失败：${err.message || err}`;
          draftState.statusTone = "err";
        } finally {
          draftState.busy = false;
          if (isBuilderActive()) renderBody();
        }
      });
      actBar.appendChild(btnSaveDraft);

      if (caps.can_publish) {
        const btnPublish = el("button", "btn-primary", "确认上架到菜单栏");
        btnPublish.type = "button";
        btnPublish.disabled = draftState.busy;
        btnPublish.addEventListener("click", async () => {
          if (draftState.busy) return;
          draftState.busy = true;
          renderBody();
          try {
            await saveAndPublishModule();
          } catch (err) {
            if (!isBuilderActive()) return;
            draftState.statusMessage = `上架失败：${err.message || err}`;
            draftState.statusTone = "err";
          } finally {
            draftState.busy = false;
            if (isBuilderActive()) renderBody();
          }
        });
        actBar.appendChild(btnPublish);
      }
      root.appendChild(actBar);

      if (draftState.previewResult) {
        const pvWrap = el("div", "mb-preview-box");
        pvWrap.appendChild(el("h4", "mb-sec-hd", "实时预览效果（未上架，关闭即不落库）"));
        const pvHost = el("div");
        pvHost.id = "mb-live-preview";
        pvWrap.appendChild(pvHost);
        root.appendChild(pvWrap);
      }

      if (editingRevs.length && caps.can_publish && draftState.editSlug) {
        const revCard = el("div", "mb-card");
        revCard.appendChild(el("h4", "mb-sec-hd", "历史版本与一键回滚"));
        editingRevs.slice(0, 8).forEach((rev) => {
          const rRow = el("div", "mb-rev-row");
          rRow.appendChild(
            el(
              "span",
              "",
              `v${rev.spec_version} · ${rev.action} · ${rev.actor_user_id}(${ROLE_LABELS[rev.actor_role] || rev.actor_role}) · ${rev.change_note || ""}`
            )
          );
          if (rev.spec_version < draftState.specVersion) {
            const rbBtn = el("button", "btn-mini", `回滚至 v${rev.spec_version}`);
            rbBtn.type = "button";
            rbBtn.disabled = draftState.busy;
            rbBtn.addEventListener("click", async () => {
              if (draftState.busy) return;
              draftState.busy = true;
              renderBody();
              try {
                const res = await API.post(
                  `/api/workbench/modules/${encodeURIComponent(draftState.editSlug)}/rollback`,
                  {
                    expected_version: draftState.specVersion,
                    target_version: rev.spec_version,
                    reason: "工作台人工回滚",
                  },
                  { "If-Match": String(draftState.specVersion) }
                );
                if (!isBuilderActive()) return;
                draftState.specVersion = res.module.spec_version;
                draftState.title = res.spec.title;
                draftState.subtitle = res.spec.subtitle || "";
                draftState.icon = res.spec.icon || "layers";
                draftState.menu_group = res.spec.menu_group || "custom";
                draftState.visibility_scope = res.module.visibility_scope || "private_owner";
                draftState.allowed_roles = Array.isArray(res.module.allowed_roles)
                  ? [...res.module.allowed_roles]
                  : [...(res.compiled_effective_roles || ["boss"])];
                draftState.pinned = Boolean(res.module.pinned);
                draftState.sections = cloneSectionsFromSpec(res.spec, datasets);
                draftState.previewResult = null;
                draftState.manualDirty = false;
                draftState.statusMessage = `已回滚至 v${rev.spec_version} 内容（当前为 v${res.module.spec_version} 草稿，请核对后重新上架）`;
                draftState.statusTone = "ok";
                await ctx.onModulesChanged(draftState.editSlug);
                try {
                  const [det, lst] = await Promise.all([
                    API.get(`/api/workbench/modules/${encodeURIComponent(draftState.editSlug)}`),
                    API.get("/api/workbench/modules", { include_archived: ctx.canPublish ? 1 : 0 }),
                  ]);
                  if (isBuilderActive()) {
                    editingRevs = det.revisions || editingRevs;
                    listResp = lst;
                  }
                } catch (_refreshErr) {
                  // 忽略列表辅助刷新失败，主回滚已完成
                }
              } catch (err) {
                if (!isBuilderActive()) return;
                draftState.statusMessage = `回滚被拦截：${err.message || err}`;
                draftState.statusTone = "err";
              } finally {
                draftState.busy = false;
                if (isBuilderActive()) renderBody();
              }
            });
            rRow.appendChild(rbBtn);
          }
          revCard.appendChild(rRow);
        });
        root.appendChild(revCard);
      }
    }

    function renderManageTab(root) {
      const mods = listResp.modules || [];
      if (!mods.length) {
        root.appendChild(el("div", "ch-empty", "当前还没有自定义模块，点上方「✨ AI 对话定制」或「🧱 积木手工拼装」即可快速建一个。"));
        return;
      }
      const list = el("div", "mb-manage-list");
      mods.forEach((m) => {
        const row = el("div", "mb-manage-row");
        const left = el("div", "mb-manage-info");
        left.appendChild(el("strong", "", `${m.title} `));
        left.appendChild(
          el(
            "span",
            `pill ${m.status === "published" ? "p-g" : m.status === "archived" ? "p-n" : "p-w"}`,
            R.STATUS_LABELS[m.status] || m.status
          )
        );
        if (m.pinned) left.appendChild(el("span", "pill p-b", "已钉主栏"));
        left.appendChild(
          el("div", "mb-hint", `v${m.spec_version} · 排序 ${m.sort_order} · 创建人 ${m.created_by}`)
        );
        row.appendChild(left);

        const acts = el("div", "mb-row-ctrl");
        if (m.status !== "archived") {
          const openBtn = el("button", "btn-mini", "打开");
          openBtn.type = "button";
          openBtn.addEventListener("click", () => {
            ctx.closeDrawer();
            ctx.onOpenModule(m.slug);
          });
          acts.appendChild(openBtn);
        }
        const editBtn = el("button", "btn-mini", "编辑/版本");
        editBtn.type = "button";
        editBtn.addEventListener("click", () => {
          openBuilder(Object.assign({}, ctx, { editSlug: m.slug, initialTab: "compose" }));
        });
        acts.appendChild(editBtn);

        if (caps.can_publish && m.status !== "archived") {
          const archBtn = el("button", "btn-mini neg", "下架");
          archBtn.type = "button";
          archBtn.addEventListener("click", async () => {
            try {
              await API.post(
                `/api/workbench/modules/${encodeURIComponent(m.slug)}/archive`,
                { expected_version: m.spec_version, reason: "工作台下架" },
                { "If-Match": String(m.spec_version) }
              );
              if (!isBuilderActive()) return;
              listResp = await API.get("/api/workbench/modules", { include_archived: 1 });
              draftState.statusMessage = `已下架模块「${m.title}」（可在编辑/版本中随时回滚恢复）`;
              draftState.statusTone = "ok";
              await ctx.onModulesChanged(null);
            } catch (err) {
              if (!isBuilderActive()) return;
              draftState.statusMessage = `下架失败：${err.message || err}`;
              draftState.statusTone = "err";
            }
            if (isBuilderActive()) renderBody();
          });
          acts.appendChild(archBtn);
        }
        row.appendChild(acts);
        list.appendChild(row);
      });
      root.appendChild(list);
    }

    renderBody();
  }

  function buildFilterQuery(filters) {
    const q = new URLSearchParams();
    Object.entries(filters || {}).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
    });
    const s = q.toString();
    return s ? `?${s}` : "";
  }

  global.SMBModuleBuilder = {
    openBuilder,
  };
})(window);
