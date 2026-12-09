/* 商贸Bot 移动端自定义模块渲染器（WO-48A 基础列表与渲染，WO-48B 补齐 AI 定制，纯 DOM 零 innerHTML） */
(function (global) {
  "use strict";

  const UI = () => global.SMBMobileUI;
  const MC = () => global.SMBMobileCharts;

  function renderDataTableAsCards(container, payload, layout, opts) {
    const cols = (payload && payload.columns) || [];
    const rows = (payload && payload.rows) || [];
    const defaultRows = Math.max(3, Number((layout && layout.mobile_default_rows) || 8));
    if (!cols.length || !rows.length) {
      container.replaceChildren(
        UI().el("div", "m-empty", String((payload && payload.empty_text) || "当前筛选下暂无明细数据")),
      );
      return;
    }

    // 寻找主标题列（优先品名/名称/客户/开单人，避免拿条码当主标题）
    const titleIdx = cols.findIndex((c) => /name|title|customer|store|product|rep|label/i.test(String(c.key || "")));
    const mainCol = cols[titleIdx >= 0 ? titleIdx : 0];
    const drillCol = cols.find((c) => Boolean(c.is_drill_ref));
    const subCol = cols.find(
      (c) => c !== mainCol && c !== drillCol && /sku|code|route|node|category|date|period|status/i.test(String(c.key || "")),
    );
    const metricCols = cols.filter((c) => c !== mainCol && c !== drillCol && c !== subCol).slice(0, 4);

    const listEl = UI().makeExpandableList(
      rows,
      (row) => {
        const rawTitle = row ? row[mainCol.key] : "";
        const titleText =
          rawTitle == null || rawTitle === ""
            ? "-"
            : UI().formatByUnit(rawTitle, mainCol.unit || "text", false);
        const subText =
          subCol && row && row[subCol.key] != null && row[subCol.key] !== ""
            ? `${subCol.label}：${UI().formatByUnit(row[subCol.key], subCol.unit || "text", false)}`
            : "";
        const metrics = metricCols.map((c) => {
          const v = row ? row[c.key] : null;
          const txt =
            v == null || v === ""
              ? c.unit === "text"
                ? "-"
                : "待核"
              : UI().formatByUnit(v, c.unit || "text", false);
          return { k: c.label || c.key, v: txt };
        });

        let footLeft = null;
        if (drillCol && row && row[drillCol.key] && row.detail_url) {
          footLeft = UI().makeDocLinkButton(row[drillCol.key], row.detail_url, "sales_order", opts);
        }
        return UI().makeBizCard({
          title: titleText,
          sub: subText,
          metrics,
          footLeft,
          footRight: footLeft ? "点单号查原单 ›" : "",
        });
      },
      {
        defaultRows,
        emptyText: String((payload && payload.empty_text) || "当前筛选下暂无明细数据"),
      },
    );
    container.replaceChildren(listEl);

    if (payload.total_count && payload.total_count > rows.length) {
      container.appendChild(
        UI().el("div", "m-card-foot", `服务端返回前 ${rows.length} 条（共 ${payload.total_count} 条）`),
      );
    }
  }

  function mountWidgetPayload(bodyEl, widgetRes, opts) {
    const payload = widgetRes.payload || { kind: "locked", reason: "组件载荷缺失" };
    const layout = widgetRes.layout || {};
    const kind = payload.kind;

    if (kind === "locked") {
      bodyEl.replaceChildren(
        UI().makeMissBox(String(payload.reason || widgetRes.title || "指标已锁定"), {
          missing_tables: (widgetRes.availability && widgetRes.availability.missing_tables) || [],
          missing_dimensions: (widgetRes.availability && widgetRes.availability.missing_dimensions) || [],
          unlock_hint: String(payload.unlock_hint || ""),
        }),
      );
      return;
    }
    if (kind === "kpi_strip") {
      const items = (payload.items || []).map((it) => {
        const tone = it.tone || "neutral";
        const stripe = tone === "neg" ? "r" : tone === "pos" ? "g" : tone === "warn" ? "o" : "b";
        return {
          label: it.label || "",
          value: UI().formatByUnit(it.value, it.unit || "count", Boolean(it.pending)),
          sub: it.sub || "",
          valCls: tone === "neutral" ? "" : tone,
          stripe,
        };
      });
      bodyEl.replaceChildren(UI().makeKpiGrid(items));
      return;
    }
    if (kind === "data_table") {
      renderDataTableAsCards(bodyEl, payload, layout, opts);
      return;
    }
    if (kind === "hbar") {
      const unit = payload.unit || "cents";
      MC().hbar(bodyEl, {
        rows: (payload.rows || []).map((r) => ({
          label: r.label,
          sub_label: r.sub_label || "",
          value: r.value,
          pending: Boolean(r.pending),
        })),
        maxRows: Math.max(3, Number(layout.mobile_default_rows || 8)),
        formatValue: (v, r) => UI().formatByUnit(v, unit, Boolean(r && r.pending)),
        emptyText: payload.empty_text || "当前筛选下暂无数据",
      });
      return;
    }
    if (kind === "bar_line") {
      const barUnit = payload.bar_unit || "cents";
      const lineUnit = payload.line_unit || "";
      MC().barLine(bodyEl, {
        rows: (payload.points || []).map((p) => ({
          label: p.label,
          fullLabel: p.label,
          barValue: p.bar_value,
          lineValue: p.line_value,
        })),
        barName: payload.bar_label || "销售额",
        lineName: payload.line_label || "单数",
        lineUnit,
        formatBar: (v) => UI().formatByUnit(v, barUnit, false),
        barShort: UI().axisFormatterForUnit(barUnit),
        emptyText: payload.empty_text || "当前筛选下暂无趋势数据",
      });
      return;
    }
    if (kind === "scatter_quadrant") {
      const xUnit = payload.x_unit || "cents";
      const yUnit = payload.y_unit || "count";
      MC().quadrantSection(bodyEl, {
        rows: (payload.items || []).map((it) => ({
          label: it.name,
          fullLabel: it.name,
          subtitle: it.sub_label || "",
          x: it.x,
          y: it.y,
          size: it.size,
          quadrant: it.quadrant,
        })),
        quadLabels: payload.quadrant_labels || [],
        xMedian: payload.x_median,
        yMedian: payload.y_median,
        xLabel: payload.x_label || "X",
        yLabel: payload.y_label || "Y",
        xUnit,
        yUnit,
        formatX: xUnit === "cents" ? UI().fmtYuan : (v) => UI().formatByUnit(v, xUnit, false),
        formatY: yUnit === "cents" ? UI().fmtYuan : (v) => UI().formatByUnit(v, yUnit, false),
        defaultRows: Math.max(3, Number(layout.mobile_default_rows || 6)),
      });
      if (payload.summary_note) {
        bodyEl.appendChild(UI().el("div", "m-card-foot", String(payload.summary_note)));
      }
      return;
    }
    if (kind === "pareto") {
      MC().pareto(bodyEl, {
        rows: (payload.rows || []).map((r) => ({
          product_name: r.label,
          label: r.label,
          sku: r.sub_label || "",
          net_sales_cents: r.value,
          cum_share_pct: r.cum_pct,
        })),
        emptyText: payload.empty_text || "当前筛选下暂无帕累托数据",
      });
      return;
    }
    if (kind === "heatmap") {
      MC().heatmapCard(bodyEl, {
        cols: payload.col_labels && payload.col_labels.length ? payload.col_labels : payload.cols || [],
        rows: (payload.rows || []).map((r) => ({ name: r.name, values_cents: r.values || [] })),
        unit: payload.unit || "cents",
        defaultRows: Math.max(3, Number(layout.mobile_default_rows || 8)),
        emptyText: payload.empty_text || "当前筛选下暂无热力图数据",
      });
      return;
    }
    if (kind === "donut") {
      const unit = payload.unit || "count";
      const slices = (payload.slices || []).map((s) => ({
        label: s.label,
        value: s.value,
        color: s.color || undefined,
      }));
      const total = slices.reduce((acc, s) => acc + Math.max(0, Number(s.value || 0)), 0);
      MC().donut(bodyEl, {
        rows: slices,
        unit,
        centerTitle: payload.center_label || "合计",
        centerValue: unit === "cents" ? UI().fmtWan(total) : UI().formatByUnit(total, unit, false),
        formatValue: unit === "cents" ? UI().fmtYuan : (v) => UI().formatByUnit(v, unit, false),
      });
      return;
    }
    if (kind === "waterfall") {
      MC().waterfall(bodyEl, {
        rows: (payload.steps || []).map((s) => ({
          label: s.label,
          displayLabel: UI().BIZ_WF_LABELS[s.label] || s.label,
          value: s.value,
          total: s.kind === "total",
          pending: s.kind === "pending" || s.value == null,
        })),
      });
      return;
    }
    if (kind === "funnel_compare") {
      MC().funnelCompare(bodyEl, {
        rows: (payload.stages || []).map((s) => ({
          label: s.label,
          value: s.value,
          pending: Boolean(s.pending) || s.value == null,
        })),
      });
      return;
    }

    bodyEl.replaceChildren(UI().el("div", "m-empty", `暂不支持的组件类型：${String(kind || "unknown")}`));
  }

  function renderModuleEnvelope(container, envelope, opts) {
    const o = opts || {};
    const mod = envelope.module || {};
    const frag = document.createDocumentFragment();

    if (!o.previewMode) {
      const topBadges = UI().el("div", "m-chip-wrap");
      topBadges.appendChild(
        UI().makePill(mod.status === "published" ? "已上架" : "草稿", mod.status === "published" ? "p-g" : "p-o"),
      );
      topBadges.appendChild(UI().makePill(`v${Number(mod.spec_version || 1)}`, "p-n"));
      if (mod.visibility_scope === "role_shared" && Array.isArray(mod.allowed_roles) && mod.allowed_roles.length) {
        topBadges.appendChild(
          UI().makePill(
            `共享：${mod.allowed_roles.map((r) => UI().ROLE_LABELS[r] || r).join("、")}`,
            "p-b",
          ),
        );
      } else {
        topBadges.appendChild(UI().makePill("仅自己可见", "p-n"));
      }

      const headCard = UI().makeCard(String(mod.title || "自定义专题"), {
        sub: String(mod.subtitle || ""),
        bodyNode: topBadges,
      });
      if (o.actions && o.actions.length) {
        const actRow = UI().el("div", "m-chip-wrap");
        actRow.style.marginTop = "10px";
        o.actions.forEach((a) => {
          const btn = UI().el("button", `m-btn m-btn-sm ${a.danger ? "m-btn-danger" : a.primary ? "m-btn-primary" : "m-btn-ghost"}`, a.label);
          btn.type = "button";
          btn.addEventListener("click", a.onClick);
          actRow.appendChild(btn);
        });
        headCard.body.appendChild(actRow);
      }
      frag.appendChild(headCard.card);
    }

    if (Array.isArray(envelope.role_diff_notes) && envelope.role_diff_notes.length) {
      const noteList = UI().el("div", "m-status-box info");
      noteList.textContent = envelope.role_diff_notes.join("；");
      frag.appendChild(noteList);
    }

    // 严格按 layout.mobile_priority（1 → 5）升序排布，同级保持原顺序稳定
    const indexed = (envelope.widgets || []).map((w, idx) => ({
      w,
      idx,
      prio: Number((w.layout && w.layout.mobile_priority) || 3),
    }));
    indexed.sort((a, b) => (a.prio !== b.prio ? a.prio - b.prio : a.idx - b.idx));

    const mountQueue = [];
    indexed.forEach(({ w }) => {
      const badge =
        w.scope_note
          ? UI().makePill(String(w.scope_note), "p-b")
          : w.availability && w.availability.status === "partial"
            ? UI().makePill("部分待核", "p-o")
            : w.availability && w.availability.status === "locked"
              ? UI().makePill("待补数/受限", "p-n")
              : null;
      const hint =
        w.availability && w.availability.unlock_hint && w.payload && w.payload.kind !== "locked"
          ? String(w.availability.unlock_hint)
          : "";
      const c = UI().makeCard(String(w.title || ""), {
        sub: w.section_title ? `分组：${w.section_title}` : "",
        rightNode: badge,
        footText: hint,
      });
      frag.appendChild(c.card);
      mountQueue.push({ body: c.body, w });
    });

    container.replaceChildren(frag);
    mountQueue.forEach(({ body, w }) => mountWidgetPayload(body, w, o));
  }

  function renderModulesHome(container, ctx) {
    const boot = ctx.boot || {};
    const mods = boot.custom_modules || [];
    const caps = boot.module_caps || {};
    const frag = document.createDocumentFragment();

    if (caps.can_create && typeof global.SMBMobileModules.openAiComposer === "function") {
      const cta = UI().el("section", "m-ai-cta");
      const ctaH3 = UI().el("h3");
      ctaH3.appendChild(UI().makeIcon("sparkle", 16));
      ctaH3.appendChild(UI().el("span", "", "AI 一句话定制经营专题"));
      cta.appendChild(ctaH3);
      cta.appendChild(
        UI().el(
          "p",
          "",
          "说你想看的门店/商品/库存/毛利看板，系统自动本地脱敏并在白名单数据积木内生成真实预览，绝不瞎算数字。",
        ),
      );
      const btn = UI().makeIconBtn("m-ai-cta-btn", "sparkle", "立即用 AI 定制新看板", 15);
      btn.id = "m-btn-open-ai-composer";
      btn.addEventListener("click", () => global.SMBMobileModules.openAiComposer(ctx, null));
      cta.appendChild(btn);
      frag.appendChild(cta);
    }

    frag.appendChild(UI().makeSecTitle("我的经营专题", `共 ${mods.length} 个`));
    if (!mods.length) {
      frag.appendChild(
        UI().el(
          "div",
          "m-empty",
          caps.can_create
            ? "还没有自定义经营专题，点上方按钮用一句话马上生成一个吧。"
            : "当前暂无向您开放的自定义经营专题。",
        ),
      );
    } else {
      const list = UI().el("div", "m-card-list");
      mods.forEach((m) => {
        const card = UI().el("div", "m-mod-card");
        card.dataset.modSlug = m.slug;
        const top = UI().el("div", "m-biz-top");
        const tw = UI().el("div", "m-biz-title-wrap");
        tw.appendChild(UI().el("div", "m-biz-title", String(m.title || m.slug)));
        if (m.subtitle) tw.appendChild(UI().el("div", "m-biz-sub", String(m.subtitle)));
        top.appendChild(tw);
        top.appendChild(
          UI().makePill(
            m.status === "published" ? (m.pinned ? "已钉主栏" : "已上架") : "草稿",
            m.status === "published" ? "p-g" : "p-o",
          ),
        );
        card.appendChild(top);

        const foot = UI().el("div", "m-biz-foot");
        const roleTxt =
          m.visibility_scope === "role_shared" && Array.isArray(m.allowed_roles) && m.allowed_roles.length
            ? `开放岗位：${m.allowed_roles.map((r) => UI().ROLE_LABELS[r] || r).join("、")}`
            : "仅自己可见";
        foot.appendChild(UI().el("span", "", `${roleTxt} · v${m.spec_version || 1}`));
        foot.appendChild(UI().el("span", "", "进入看板 ›"));
        card.appendChild(foot);

        card.addEventListener("click", () => ctx.goTab(`m:${m.slug}`));
        list.appendChild(card);
      });
      frag.appendChild(list);
    }

    container.replaceChildren(frag);
  }

  // ── 手机端「AI 一句话定制」底部弹层（WO-48B：复用 /compose + 脱敏绿标 + 最小权限默认 + 1A 轻微调）──
  const MENU_GROUP_LABELS = {
    custom: "我的专题",
    boss_topic: "老板经营专题",
    ops_board: "运营看板",
    finance_board: "财务专题",
  };

  function buildFilterQuery(filters) {
    const q = new URLSearchParams();
    Object.entries(filters || {}).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
    });
    const s = q.toString();
    return s ? `?${s}` : "";
  }

  function buildStarterChips(catalogMap, isEditing) {
    if (isEditing) {
      const chips = [];
      if (catalogMap.has("stores.warning_list")) chips.push("再加一张沉默与流失预警门店清单");
      if (catalogMap.has("products.pareto_abc")) chips.push("再加一张热销商品帕累托贡献图");
      if (catalogMap.has("stock.health_alerts")) chips.push("补充库存缺货与临期预警");
      if (catalogMap.has("finance.ar_top_balances")) chips.push("补充客户应收账款排行");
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
    if (catalogMap.has("finance.margin_waterfall") || catalogMap.has("finance.ar_top_balances")) {
      chips.push("帮我拼一个毛利瀑布和应收账款专报");
    }
    if (catalogMap.has("team.order_taker_ranking")) {
      chips.push("给我建一个开单人产出与接单排行模块");
    }
    if (catalogMap.has("sales.daily_trend") && chips.length < 4) {
      chips.push("看近一段时间的每日销售走势和线路分布");
    }
    return chips.slice(0, 4);
  }

  function cloneSections(spec) {
    const raw = spec && Array.isArray(spec.sections) ? spec.sections : [];
    return raw
      .map((s, si) => ({
        id: String((s && s.id) || `sec_${si + 1}`),
        title: String((s && s.title) || "核心内容"),
        widgets: ((s && s.widgets) || []).map((w) => JSON.parse(JSON.stringify(w))),
      }))
      .filter((s) => s.widgets.length > 0);
  }

  function flattenWidgets(sections) {
    const out = [];
    (sections || []).forEach((sec, si) => {
      (sec.widgets || []).forEach((w, wi) => {
        out.push({ sec, si, w, wi });
      });
    });
    return out;
  }

  function computeEffectiveRoles(sections, catalogMap) {
    let eff = null;
    flattenWidgets(sections).forEach(({ w }) => {
      const ds = catalogMap.get(w.dataset_id);
      if (!ds) return;
      const set = new Set(ds.allowed_roles || []);
      eff = eff === null ? set : new Set([...eff].filter((r) => set.has(r)));
    });
    return eff ? [...eff] : [];
  }

  async function openAiComposer(ctx, editSlug) {
    const API = global.SMBAPI;
    const sheetTitle = editSlug ? "AI 微调经营专题" : "AI 一句话定制看板";
    const sheetToken = UI().openSheet(sheetTitle, [
      UI().el("div", "m-loading", "正在加载当前岗位可用的可信数据积木目录…"),
    ]);

    let catalogResp;
    let editingMod = null;
    try {
      const reqs = [API.get("/api/workbench/modules/catalog")];
      if (editSlug) reqs.push(API.get(`/api/workbench/modules/${encodeURIComponent(editSlug)}`));
      const results = await Promise.all(reqs);
      if (!UI().isSheetActive(sheetToken)) return;
      catalogResp = results[0];
      if (results[1]) editingMod = results[1];
    } catch (err) {
      if (!UI().isSheetActive(sheetToken)) return;
      UI().openSheet(sheetTitle, [
        UI().el("div", "m-status-box err", `无法打开 AI 定制：${err && err.message ? err.message : err}`),
      ]);
      return;
    }

    const datasets = catalogResp.datasets || [];
    const caps = catalogResp.capabilities || {};
    const catalogMap = new Map(datasets.map((d) => [d.dataset_id, d]));
    let aiReqSeq = 0;

    const st = {
      editSlug: editingMod ? editingMod.module.slug : null,
      editStatus: editingMod ? editingMod.module.status || "draft" : "draft",
      specVersion: editingMod ? editingMod.module.spec_version : 1,
      title: editingMod ? editingMod.spec.title : "我的自定义经营专题",
      subtitle: editingMod ? editingMod.spec.subtitle || "" : "",
      icon: editingMod ? editingMod.spec.icon || "layers" : "layers",
      menu_group: editingMod ? editingMod.spec.menu_group || "custom" : "custom",
      // 最小权限原则：新建绝不自动钉选、绝不自动勾选共享
      pinned: editingMod ? Boolean(editingMod.module.pinned) : false,
      visibility_scope: editingMod ? editingMod.module.visibility_scope || "private_owner" : "private_owner",
      allowed_roles: editingMod ? [...(editingMod.module.allowed_roles || [])] : ["boss"],
      initialAllowedRoles: editingMod ? [...(editingMod.module.allowed_roles || [])] : [],
      sections: editingMod ? cloneSections(editingMod.spec) : [],
      prompt: "",
      loading: false,
      aiResult: null,
      pendingAiResult: null,
      clarifyAnswers: {},
      previewEnvelope: null,
      statusMsg: "",
      statusTone: "info",
      aiVisibilityHint: "",
      redactedPrompt: "",
      manualDirty: false,
    };

    function applyAiResultToDraft(res) {
      if (!res || !res.spec) return;
      st.title = res.spec.title || st.title;
      st.subtitle = res.spec.subtitle || "";
      st.icon = res.spec.icon || st.icon || "layers";
      st.menu_group = res.spec.menu_group || "custom";
      if (!st.editSlug) {
        st.pinned = false;
        st.visibility_scope = "private_owner";
      }
      st.sections = cloneSections(res.spec);
      if (res.suggested_visibility_scope === "role_shared" && Array.isArray(res.suggested_roles) && res.suggested_roles.length) {
        const names = res.suggested_roles.map((r) => UI().ROLE_LABELS[r] || r).join("、");
        st.aiVisibilityHint = `AI 建议开放给：${names}（默认仍保持「仅自己可见」，如需共享请在下方手动勾选）。`;
      } else {
        st.aiVisibilityHint = "";
      }
      if (res.sanitization_summary && typeof res.sanitization_summary.redacted_prompt === "string") {
        st.redactedPrompt = res.sanitization_summary.redacted_prompt;
      }
      st.previewEnvelope = res.envelope || null;
      st.manualDirty = false;
      st.pendingAiResult = null;
    }

    function buildSpecPayload() {
      let runningIdx = 0;
      const secs = (st.sections || [])
        .map((sec, si) => ({
          id: (sec.id || `sec_${si + 1}`).trim() || `sec_${si + 1}`,
          title: (sec.title || "核心内容").trim() || "核心内容",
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
        title: (st.title || "").trim() || "自定义专题",
        subtitle: (st.subtitle || "").trim(),
        icon: st.icon || "layers",
        menu_group: st.menu_group,
        pinned: Boolean(st.pinned && caps.can_publish),
        default_filters: { preset: "default", enabled: ["period", "dim", "warehouse", "category"] },
        sections: secs,
      };
    }

    async function refreshLivePreview() {
      const myReq = ++aiReqSeq;
      st.loading = true;
      st.statusMsg = "正在按调整后的卡片顺序重新生成实时预览…";
      st.statusTone = "info";
      paintSheet();
      try {
        const res = await API.post(`/api/workbench/modules/preview${buildFilterQuery(ctx.filters)}`, {
          spec: buildSpecPayload(),
          visibility_scope: st.visibility_scope,
          allowed_roles: st.visibility_scope === "role_shared" ? st.allowed_roles : null,
        });
        if (!UI().isSheetActive(sheetToken) || myReq !== aiReqSeq) return;
        st.previewEnvelope = res.envelope || null;
        st.statusMsg = "实时预览已更新（未上架前不写库）。";
        st.statusTone = "ok";
      } catch (err) {
        if (!UI().isSheetActive(sheetToken) || myReq !== aiReqSeq) return;
        st.statusMsg = `预览刷新失败：${err && err.message ? err.message : err}`;
        st.statusTone = "err";
      } finally {
        if (myReq === aiReqSeq) st.loading = false;
      }
      if (UI().isSheetActive(sheetToken) && myReq === aiReqSeq) paintSheet();
    }

    async function runCompose(useClarifications) {
      if (st.loading) return;
      const promptText = (st.prompt || "").trim();
      if (promptText.length < 2) {
        st.statusMsg = "请先用一句话说出你想看的经营看板（至少 2 个字）。";
        st.statusTone = "err";
        paintSheet();
        return;
      }
      const myReq = ++aiReqSeq;
      st.loading = true;
      st.statusMsg = "正在本地脱敏敏感实体并按白名单数据积木生成真实预览…";
      st.statusTone = "info";
      paintSheet();
      try {
        const res = await API.post(`/api/workbench/modules/compose${buildFilterQuery(ctx.filters)}`, {
          prompt: promptText,
          clarifications: useClarifications ? st.clarifyAnswers : {},
          base_slug: st.editSlug || null,
        });
        if (!UI().isSheetActive(sheetToken) || myReq !== aiReqSeq) return;
        st.aiResult = res;
        if (res.mode === "compose") {
          st.clarifyAnswers = {};
          if (st.manualDirty) {
            st.pendingAiResult = res;
            st.statusMsg = "新 AI 方案已生成（检测到你刚手工微调过卡片，未自动覆盖，可点下方按钮手动应用）。";
            st.statusTone = "info";
          } else {
            applyAiResultToDraft(res);
            const warnTxt =
              res.readiness_warnings && res.readiness_warnings.length
                ? `（提示：${res.readiness_warnings.join("；")}）`
                : "";
            st.statusMsg = `已通过全部 6 道安全门禁${warnTxt}，请核对下方真实数据预览后决定是否上架：`;
            st.statusTone = "ok";
          }
        } else if (res.mode === "clarify") {
          st.clarifyAnswers = {};
          (res.questions || []).forEach((q) => {
            if (q.options && q.options.length) st.clarifyAnswers[q.id] = q.options[0];
          });
          st.statusMsg = "为了拼得更准，请先点选下方小问题：";
          st.statusTone = "info";
        } else {
          st.statusMsg = res.explanation || "当前需求超出底座已接入数据范围，请点选下方已有积木。";
          st.statusTone = "err";
        }
      } catch (err) {
        if (!UI().isSheetActive(sheetToken) || myReq !== aiReqSeq) return;
        st.statusMsg = `AI 组页暂未完成：${err && err.message ? err.message : err}`;
        st.statusTone = "err";
      } finally {
        if (myReq === aiReqSeq) st.loading = false;
      }
      if (UI().isSheetActive(sheetToken) && myReq === aiReqSeq) paintSheet();
    }

    async function saveDraft() {
      const payload = buildSpecPayload();
      let saved;
      if (st.editSlug) {
        saved = await API.put(
          `/api/workbench/modules/${encodeURIComponent(st.editSlug)}`,
          {
            spec: payload,
            expected_version: st.specVersion,
            source_prompt: st.redactedPrompt || "",
          },
          { "If-Match": String(st.specVersion) },
        );
      } else {
        saved = await API.post("/api/workbench/modules", {
          spec: payload,
          source_prompt: st.redactedPrompt || "",
        });
      }
      st.editSlug = saved.module.slug;
      st.editStatus = saved.module.status || st.editStatus;
      st.specVersion = saved.module.spec_version;
      st.manualDirty = false;
      return saved;
    }

    async function saveAndPublish() {
      const effRoles = computeEffectiveRoles(st.sections, catalogMap);
      const validSelectedRoles = (st.allowed_roles || []).filter((r) => effRoles.includes(r));
      const droppedRoles = (st.allowed_roles || []).filter((r) => !effRoles.includes(r));
      if (st.visibility_scope === "role_shared" && !validSelectedRoles.length) {
        throw new Error("按岗位共享上架时，请至少勾选 1 个当前允许开放的岗位");
      }
      if (
        st.visibility_scope === "role_shared" &&
        droppedRoles.length > 0 &&
        typeof global.confirm === "function"
      ) {
        const dropNames = droppedRoles.map((r) => UI().ROLE_LABELS[r] || r).join("、");
        if (
          !global.confirm(
            `当前包含较高敏感度数据卡片，原共享岗位「${dropNames}」已超出可开放范围，上架后将自动收窄为允许岗位。确认继续上架吗？`,
          )
        ) {
          return;
        }
      }

      const payload = buildSpecPayload();
      let pub;
      if (st.editSlug) {
        // 闭环 P1-4：已有模块（特别是已上架模块）走单次原子事务 POST /publish（携 spec），
        // 避免先 PUT 改线上后 /publish 失败导致的部分写入不一致。
        pub = await API.post(
          `/api/workbench/modules/${encodeURIComponent(st.editSlug)}/publish`,
          {
            expected_version: st.specVersion,
            spec: payload,
            source_prompt: st.redactedPrompt || "",
            visibility_scope: st.visibility_scope,
            allowed_roles: st.visibility_scope === "role_shared" ? validSelectedRoles : null,
            pinned: Boolean(st.pinned && caps.can_publish),
          },
          { "If-Match": String(st.specVersion) },
        );
      } else {
        const saved = await saveDraft();
        const slug = saved.module.slug;
        const ver = saved.module.spec_version;
        pub = await API.post(
          `/api/workbench/modules/${encodeURIComponent(slug)}/publish`,
          {
            expected_version: ver,
            visibility_scope: st.visibility_scope,
            allowed_roles: st.visibility_scope === "role_shared" ? validSelectedRoles : null,
            pinned: Boolean(st.pinned && caps.can_publish),
          },
          { "If-Match": String(ver) },
        );
      }
      st.editSlug = pub.module.slug;
      st.editStatus = pub.module.status || "published";
      st.specVersion = pub.module.spec_version;
      st.manualDirty = false;
      UI().showToast(`已上架「${pub.module.title}」`);
      UI().closeSheet();
      await ctx.refreshModules(pub.module.slug, true);
    }

    function paintSheet() {
      if (!UI().isSheetActive(sheetToken)) return;
      const bodyEl = document.getElementById("m-sheet-body");
      const footEl = document.getElementById("m-sheet-foot");
      if (!bodyEl || !footEl) return;
      MC().disposeInside(bodyEl);

      const frag = document.createDocumentFragment();

      // 隐私防线胶囊提示
      const privPill = UI().el("span", "m-pill p-g");
      privPill.appendChild(UI().makeIcon("shield", 13));
      privPill.appendChild(UI().el("span", "", "隐私保护：已知实体/敏感数字本地脱敏，绝不发业务明细行"));
      privPill.style.whiteSpace = "normal";
      privPill.style.borderRadius = "9px";
      privPill.style.padding = "6px 9px";
      frag.appendChild(privPill);

      // 快捷提示词胶囊
      const chips = buildStarterChips(catalogMap, Boolean(st.editSlug));
      if (chips.length) {
        const chipWrap = UI().el("div", "m-chip-wrap");
        chips.forEach((txt) => {
          const btn = UI().el("button", "m-chip", txt);
          btn.type = "button";
          btn.disabled = st.loading;
          btn.addEventListener("click", () => {
            if (st.loading) return;
            st.prompt = txt;
            const ta = document.getElementById("m-ai-prompt-input");
            if (ta) ta.value = txt;
          });
          chipWrap.appendChild(btn);
        });
        frag.appendChild(chipWrap);
      }

      const ta = document.createElement("textarea");
      ta.id = "m-ai-prompt-input";
      ta.className = "m-textarea";
      ta.maxLength = 500;
      ta.disabled = st.loading;
      ta.placeholder = st.editSlug
        ? "例如：再加一张沉默预警门店清单，或者删掉热力图…"
        : "例如：帮我建一个重点门店沉默预警和每日销售走势看板…";
      ta.value = st.prompt;
      ta.addEventListener("input", () => {
        st.prompt = ta.value;
      });
      frag.appendChild(ta);

      const genBtn = UI().makeIconBtn(
        "m-btn m-btn-primary m-btn-full",
        st.loading ? "" : "sparkle",
        st.loading ? "正在脱敏并生成预览…" : "AI 生成预览（零写库）",
        15,
      );
      genBtn.id = "m-btn-ai-run";
      genBtn.type = "button";
      genBtn.disabled = st.loading;
      genBtn.addEventListener("click", () => runCompose(false));
      frag.appendChild(genBtn);

      if (st.statusMsg) {
        frag.appendChild(UI().el("div", `m-status-box ${st.statusTone}`, st.statusMsg));
      }

      if (st.pendingAiResult) {
        const applyPend = UI().el("button", "m-btn m-btn-primary m-btn-sm", "应用刚生成的 AI 方案（覆盖微调）");
        applyPend.type = "button";
        applyPend.addEventListener("click", () => {
          applyAiResultToDraft(st.pendingAiResult);
          st.statusMsg = "已应用最新 AI 方案，请核对下方真实数据预览。";
          st.statusTone = "ok";
          paintSheet();
        });
        frag.appendChild(applyPend);
      }

      const aiRes = st.aiResult;
      if (aiRes) {
        const badgeRow = UI().el("div", "m-chip-wrap");
        badgeRow.appendChild(
          UI().makePill(
            aiRes.engine === "llm_verified" ? "AI 编排 · 6道门禁已验" : "本地确定性规则组页",
            aiRes.engine === "llm_verified" ? "p-g" : "p-b",
          ),
        );
        const san = aiRes.sanitization_summary || {};
        const entCnt = Number(san.entities_masked || 0);
        const patCnt = Number(san.patterns_masked || 0);
        const sanPill = UI().makePill(
          entCnt + patCnt > 0
            ? `隐私脱敏：已替换 ${entCnt} 处实体 / ${patCnt} 处数字`
            : "隐私保护：零业务明细行出网",
          "p-g",
        );
        sanPill.id = "m-ai-privacy-pill";
        badgeRow.appendChild(sanPill);
        frag.appendChild(badgeRow);

        if (aiRes.explanation) {
          frag.appendChild(UI().el("div", "m-card-sub", String(aiRes.explanation)));
        }

        // 分支 1：引导选择题
        if (aiRes.mode === "clarify") {
          (aiRes.questions || []).forEach((q) => {
            const optWrap = UI().el("div", "m-chip-wrap");
            (q.options || []).forEach((opt) => {
              const active = st.clarifyAnswers[q.id] === opt;
              const oBtn = UI().el("button", `m-chip${active ? " on" : ""}`, opt);
              oBtn.type = "button";
              oBtn.disabled = st.loading;
              oBtn.addEventListener("click", () => {
                st.clarifyAnswers[q.id] = opt;
                paintSheet();
              });
              optWrap.appendChild(oBtn);
            });
            frag.appendChild(UI().makeCard(String(q.question || "请选择关注重点"), { bodyNode: optWrap }).card);
          });
          const subBtn = UI().el(
            "button",
            "m-btn m-btn-primary m-btn-full",
            st.loading ? "正在生成…" : "按已选项生成真实预览",
          );
          subBtn.id = "m-btn-ai-clarify-go";
          subBtn.type = "button";
          subBtn.disabled = st.loading;
          subBtn.addEventListener("click", () => runCompose(true));
          frag.appendChild(subBtn);
          if (flattenWidgets(st.sections).length > 0) {
            const backBtn = UI().el("button", "m-btn m-btn-ghost m-btn-sm", "跳过追问，返回继续编辑已有草稿");
            backBtn.type = "button";
            backBtn.addEventListener("click", () => {
              st.aiResult = null;
              st.statusMsg = "已回到当前草稿，可继续调整或保存上架。";
              st.statusTone = "info";
              paintSheet();
            });
            frag.appendChild(backBtn);
          }
        } else if (aiRes.mode === "unsupported") {
          const sug = aiRes.suggested_datasets || [];
          if (sug.length) {
            const sugWrap = UI().el("div", "m-chip-wrap");
            sug.forEach((ds) => {
              const b = UI().el("button", "m-chip", String(ds.title || ds.dataset_id));
              b.type = "button";
              b.disabled = st.loading;
              b.addEventListener("click", () => {
                st.prompt = `帮我做一个「${ds.title}」分析看板`;
                runCompose(false);
              });
              sugWrap.appendChild(b);
            });
            frag.appendChild(UI().makeCard("可直接使用以下已接入积木", { bodyNode: sugWrap }).card);
          }
          if (flattenWidgets(st.sections).length > 0) {
            const backBtn = UI().el("button", "m-btn m-btn-ghost m-btn-sm", "返回继续编辑已有草稿");
            backBtn.type = "button";
            backBtn.addEventListener("click", () => {
              st.aiResult = null;
              st.statusMsg = "已回到当前草稿，可继续调整或保存上架。";
              st.statusTone = "info";
              paintSheet();
            });
            frag.appendChild(backBtn);
          }
        }
      }

      // 已有草稿卡片时（无论是否经历 clarify/unsupported，均保留编辑与保存入口）
      const flat = flattenWidgets(st.sections);
      let pvHost = null;
      if (flat.length) {
        const cfgBody = UI().el("div", "m-card-list");
        const titleField = UI().el("label", "m-field", "专题名称");
        const titleInp = document.createElement("input");
        titleInp.id = "m-ai-title-input";
        titleInp.type = "text";
        titleInp.maxLength = 60;
        titleInp.value = st.title;
        titleInp.addEventListener("input", () => {
          st.title = titleInp.value;
          st.manualDirty = true;
        });
        titleField.appendChild(titleInp);
        cfgBody.appendChild(titleField);

        const grpField = UI().el("label", "m-field", "分组归属");
        const grpSel = document.createElement("select");
        Object.entries(MENU_GROUP_LABELS).forEach(([k, v]) => {
          const o = document.createElement("option");
          o.value = k;
          o.textContent = v;
          if (k === st.menu_group) o.selected = true;
          grpSel.appendChild(o);
        });
        grpSel.addEventListener("change", () => {
          st.menu_group = grpSel.value;
          st.manualDirty = true;
        });
        grpField.appendChild(grpSel);
        cfgBody.appendChild(grpField);

        // 岗位权限控制（最小权限默认 private_owner + 不自动钉选；绝不静默丢弃既有共享岗位）
        const effRoles = computeEffectiveRoles(st.sections, catalogMap);
        const droppedRoles = (st.allowed_roles || []).filter((r) => !effRoles.includes(r));
        cfgBody.appendChild(
          UI().el(
            "div",
            "m-card-sub",
            `最高可开放岗位：${effRoles.map((r) => UI().ROLE_LABELS[r] || r).join("、") || "无"}`,
          ),
        );
        if (st.aiVisibilityHint) {
          cfgBody.appendChild(UI().el("div", "m-card-sub", st.aiVisibilityHint));
        }

        if (caps.can_publish) {
          const rWrap = UI().el("div", "m-radio-row");
          [
            ["private_owner", "仅自己可见（默认最小权限）"],
            ["role_shared", "按岗位共享上架"],
          ].forEach(([val, lbl]) => {
            const lab = UI().el("label", "m-check-label");
            const inp = document.createElement("input");
            inp.type = "radio";
            inp.name = "m-ai-vscope";
            inp.value = val;
            inp.checked = st.visibility_scope === val;
            inp.addEventListener("change", () => {
              st.visibility_scope = val;
              if (val === "role_shared" && !st.allowed_roles.some((r) => effRoles.includes(r)) && effRoles.length) {
                st.allowed_roles = [effRoles[0]];
              }
              paintSheet();
            });
            lab.appendChild(inp);
            lab.appendChild(document.createTextNode(lbl));
            rWrap.appendChild(lab);
          });
          cfgBody.appendChild(rWrap);

          if (st.visibility_scope === "role_shared") {
            if (droppedRoles.length > 0) {
              const dropNames = droppedRoles.map((r) => UI().ROLE_LABELS[r] || r).join("、");
              cfgBody.appendChild(
                UI().el(
                  "div",
                  "m-status-box err",
                  `权限变更提醒：新卡片敏感度更高，原共享岗位「${dropNames}」已超出可开放范围，上架后将自动收窄至下方允许岗位。`,
                ),
              );
            }
            const rc = UI().el("div", "m-role-checks");
            const allDisplayRoles = [...effRoles, ...droppedRoles.filter((r) => !effRoles.includes(r))];
            allDisplayRoles.forEach((r) => {
              const allowed = effRoles.includes(r);
              const lab = UI().el("label", "m-check-label");
              if (!allowed) lab.style.opacity = "0.55";
              const cb = document.createElement("input");
              cb.type = "checkbox";
              cb.checked = allowed && st.allowed_roles.includes(r);
              cb.disabled = !allowed;
              cb.addEventListener("change", () => {
                if (!allowed) return;
                if (cb.checked) {
                  if (!st.allowed_roles.includes(r)) st.allowed_roles.push(r);
                } else {
                  st.allowed_roles = st.allowed_roles.filter((x) => x !== r);
                }
              });
              lab.appendChild(cb);
              lab.appendChild(
                document.createTextNode(
                  allowed ? UI().ROLE_LABELS[r] || r : `${UI().ROLE_LABELS[r] || r}（当前敏感度不可开放）`,
                ),
              );
              rc.appendChild(lab);
            });
            cfgBody.appendChild(rc);
          }

          const pinLab = UI().el("label", "m-check-label");
          const pinCb = document.createElement("input");
          pinCb.type = "checkbox";
          pinCb.checked = Boolean(st.pinned);
          pinCb.addEventListener("change", () => {
            st.pinned = pinCb.checked;
          });
          pinLab.appendChild(pinCb);
          pinLab.appendChild(document.createTextNode("同时钉选到电脑版主导航栏（默认不勾选）"));
          cfgBody.appendChild(pinLab);
        }

        // 选项 1A：手机轻微调（上下调序 / 移除卡片）+ 电脑版精调入口
        const tweakList = UI().el("div", "m-card-list");
        flat.forEach(({ sec, wi, w }, flatIdx) => {
          const row = UI().el("div", "m-widget-tweak-row");
          row.appendChild(UI().el("span", "m-widget-tweak-title", `${flatIdx + 1}. ${w.title || w.dataset_id}`));
          const btns = UI().el("div", "m-widget-tweak-btns");
          if (wi > 0) {
            const up = UI().el("button", "m-btn m-btn-ghost m-btn-sm", "↑");
            up.type = "button";
            up.addEventListener("click", () => {
              const tmp = sec.widgets[wi - 1];
              sec.widgets[wi - 1] = sec.widgets[wi];
              sec.widgets[wi] = tmp;
              st.manualDirty = true;
              refreshLivePreview();
            });
            btns.appendChild(up);
          }
          if (flat.length > 1) {
            const del = UI().el("button", "m-btn m-btn-danger m-btn-sm", "移除");
            del.type = "button";
            del.addEventListener("click", () => {
              sec.widgets.splice(wi, 1);
              st.sections = st.sections.filter((s) => s.widgets.length > 0);
              st.manualDirty = true;
              refreshLivePreview();
            });
            btns.appendChild(del);
          }
          row.appendChild(btns);
          tweakList.appendChild(row);
        });
        cfgBody.appendChild(UI().el("div", "m-card-sub", "已选卡片（可删减或上移顺序，更复杂的参数微调可去电脑版）："));
        cfgBody.appendChild(tweakList);

        const pcTweak = UI().el("a", "m-btn m-btn-ghost m-btn-sm");
        pcTweak.appendChild(UI().makeIcon("blocks", 14));
        pcTweak.appendChild(UI().el("span", "", "去电脑版精调完整积木 ›"));
        const pcHref =
          typeof API.buildSwitchUrl === "function"
            ? API.buildSwitchUrl("/cockpit?desktop=1")
            : API.withDemo("/cockpit?desktop=1");
        pcTweak.setAttribute("href", pcHref);
        pcTweak.style.textDecoration = "none";
        pcTweak.addEventListener("click", () => {
          try {
            global.sessionStorage.setItem("smb_mobile_banner_dismissed", "1");
          } catch (_e) {
            /* ignore */
          }
        });
        cfgBody.appendChild(pcTweak);

        frag.appendChild(UI().makeCard("核对名称、权限与卡片", { bodyNode: cfgBody }).card);

        if (st.previewEnvelope) {
          pvHost = UI().el("div", "");
          pvHost.id = "m-ai-live-preview";
          frag.appendChild(
            UI().makeCard(
              st.editStatus === "published"
                ? "手机真数据预览（点击确认更新前不写库）"
                : "手机真数据预览（未上架前不写库）",
              {
                sub: "按 mobile_priority 排布",
                bodyNode: pvHost,
              },
            ).card,
          );
        }
      }

      bodyEl.replaceChildren(frag);
      if (pvHost && st.previewEnvelope) {
        renderModuleEnvelope(pvHost, st.previewEnvelope, {
          previewMode: true,
          onPreviewBlock: (docNo) => {
            let tip = pvHost.querySelector(".m-preview-tip");
            if (!tip) {
              tip = UI().el("div", "m-preview-tip", "");
              pvHost.insertBefore(tip, pvHost.firstChild);
            }
            tip.textContent = `预览态已锁定原单穿透（单据：${docNo}），避免覆盖草稿；确认上架后即可点单号查原单。`;
          },
        });
      }

      // 底部操作栏（只要已有草稿卡片就始终可保存/上架，不在 clarify/unsupported 态锁死）
      footEl.replaceChildren();
      if (flat.length) {
        const isLivePublished = Boolean(st.editSlug && st.editStatus === "published");
        const draftBtn = UI().el(
          "button",
          "m-btn m-btn-ghost",
          isLivePublished ? "仅更新内容(立即生效)" : st.editSlug ? "保存草稿修改" : "存私有草稿",
        );
        draftBtn.id = "m-btn-ai-save-draft";
        draftBtn.type = "button";
        draftBtn.style.flex = "1";
        draftBtn.disabled = st.loading;
        draftBtn.addEventListener("click", async () => {
          if (
            isLivePublished &&
            typeof global.confirm === "function" &&
            !global.confirm("该模块当前处于已上架状态，保存修改会立即对可见岗位生效（可见范围不变）。确认立即更新吗？")
          ) {
            return;
          }
          try {
            const saved = await saveDraft();
            if (!UI().isSheetActive(sheetToken)) return;
            UI().showToast(
              isLivePublished ? `已更新线上专题「${saved.module.title}」` : `已保存草稿「${saved.module.title}」`,
            );
            st.statusMsg = isLivePublished
              ? `已更新线上专题「${saved.module.title}」（v${saved.module.spec_version}）`
              : `已保存草稿「${saved.module.title}」（v${saved.module.spec_version}）`;
            st.statusTone = "ok";
            await ctx.refreshModules(saved.module.slug, false);
            paintSheet();
          } catch (err) {
            if (!UI().isSheetActive(sheetToken)) return;
            st.statusMsg = `保存失败：${err && err.message ? err.message : err}`;
            st.statusTone = "err";
            paintSheet();
          }
        });
        footEl.appendChild(draftBtn);

        if (caps.can_publish) {
          const pubBtn = UI().el(
            "button",
            "m-btn m-btn-primary",
            isLivePublished ? "原子更新并上架" : "确认上架到菜单",
          );
          pubBtn.id = "m-btn-ai-publish";
          pubBtn.type = "button";
          pubBtn.style.flex = "1.4";
          pubBtn.disabled = st.loading;
          pubBtn.addEventListener("click", async () => {
            try {
              await saveAndPublish();
            } catch (err) {
              if (!UI().isSheetActive(sheetToken)) return;
              st.statusMsg = `上架失败：${err && err.message ? err.message : err}`;
              st.statusTone = "err";
              paintSheet();
            }
          });
          footEl.appendChild(pubBtn);
        }
        footEl.classList.remove("hidden");
      } else {
        footEl.classList.add("hidden");
      }
    }

    paintSheet();
  }

  global.SMBMobileModules = {
    renderModuleEnvelope,
    renderModulesHome,
    openAiComposer,
  };
})(window);
