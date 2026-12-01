/* 商贸Bot 通用声明式模块渲染引擎（WO-46：严格按服务端 WidgetPayload.kind + unit 分发） */
(function (global) {
  "use strict";

  const C = () => global.SMBCharts;
  const W = () => global.SMBWidgets;

  const ROLE_LABELS = {
    boss: "老板",
    admin: "管理员",
    finance: "财务",
    scm: "供应链",
    ops: "运营",
    sales: "业务员",
  };

  const STATUS_LABELS = {
    draft: "草稿（本人及管理员可见）",
    published: "已上架菜单",
    archived: "已下架",
  };

  const RENDERERS = {
    kpi_strip(el, payload) {
      W().renderKpiStrip(el, payload);
    },
    data_table(el, payload) {
      W().renderDataTable(el, payload);
    },
    locked(el, payload) {
      W().renderLockedCard(el, payload);
    },
    hbar(el, payload) {
      const unit = payload.unit || "cents";
      const fmtVal = (v, r) =>
        W().formatByUnit(v, unit, Boolean(r && r.pending));
      C().hbar(el, {
        rows: (payload.rows || []).map((r) => ({
          label: r.label,
          value: r.value,
          pending: Boolean(r.pending),
        })),
        formatValue: fmtVal,
        axisFormat: W().axisFormatterForUnit(unit),
        emptyText: payload.empty_text || "当前筛选下暂无数据",
      });
    },
    bar_line(el, payload) {
      const barUnit = payload.bar_unit || "cents";
      C().barLine(el, {
        rows: (payload.points || []).map((p) => ({
          label: p.label,
          barValue: p.bar_value,
          lineValue: p.line_value,
        })),
        barName: payload.bar_label || "销售额",
        lineName: payload.line_label || "单数",
        formatBar: (v) => W().formatByUnit(v, barUnit, false),
        barShort: W().axisFormatterForUnit(barUnit),
        emptyText: payload.empty_text || "当前筛选下暂无趋势数据",
      });
    },
    scatter_quadrant(el, payload) {
      const xUnit = payload.x_unit || "cents";
      const yUnit = payload.y_unit || "count";
      const formatX =
        xUnit === "cents"
          ? C().fmtYuan
          : (v) => W().formatByUnit(v, xUnit, false);
      const formatY =
        yUnit === "cents"
          ? C().fmtYuan
          : (v) => W().formatByUnit(v, yUnit, false);
      C().scatterQuadrant(el, {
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
        formatX,
        formatY,
      });
      if (payload.summary_note) {
        const foot = document.createElement("div");
        foot.className = "card-foot";
        foot.textContent = String(payload.summary_note);
        el.appendChild(foot);
      }
    },
    pareto(el, payload) {
      C().pareto(el, {
        rows: (payload.rows || []).map((r) => ({
          product_name: r.label,
          label: r.label,
          sku: r.sub_label || "",
          net_sales_cents: r.value,
          cum_share_pct: r.cum_pct,
        })),
        emptyText: payload.empty_text || "当前筛选下暂无帕累托数据",
      });
    },
    heatmap(el, payload) {
      C().heatmap(el, {
        cols: payload.col_labels && payload.col_labels.length ? payload.col_labels : payload.cols || [],
        rows: (payload.rows || []).map((r) => ({
          name: r.name,
          values_cents: r.values || [],
        })),
        emptyText: payload.empty_text || "当前筛选下暂无热力图数据",
      });
    },
    donut(el, payload) {
      const unit = payload.unit || "count";
      const slices = (payload.slices || []).map((s) => ({
        label: s.label,
        value: s.value,
        color: s.color || undefined,
      }));
      const total = slices.reduce((acc, s) => acc + Math.max(0, Number(s.value || 0)), 0);
      const formatValue =
        unit === "cents"
          ? C().fmtYuan
          : (v) => W().formatByUnit(v, unit, false);
      const centerValue =
        unit === "cents"
          ? C().fmtWan(total)
          : W().formatByUnit(total, unit, false);
      C().donut(el, {
        rows: slices,
        centerTitle: payload.center_label || "合计",
        centerValue,
        formatValue,
      });
    },
    waterfall(el, payload) {
      C().waterfall(el, {
        rows: (payload.steps || []).map((s) => ({
          label: s.label,
          value: s.value,
          total: s.kind === "total",
          pending: s.kind === "pending" || s.value == null,
        })),
      });
    },
    funnel_compare(el, payload) {
      C().funnelCompare(el, {
        rows: (payload.stages || []).map((s) => ({
          label: s.label,
          value: s.value,
          pending: Boolean(s.pending) || s.value == null,
        })),
      });
    },
  };

  function buildWidgetCard(widgetRes) {
    const card = document.createElement("div");
    card.className = `card mod-col-${widgetRes.layout && widgetRes.layout.pc_cols === 6 ? 6 : 12}`;

    const hd = document.createElement("div");
    hd.className = "card-hd";
    const h3 = document.createElement("h3");
    h3.textContent = String(widgetRes.title || "");
    hd.appendChild(h3);

    const metaWrap = document.createElement("div");
    metaWrap.className = "mod-card-meta";
    if (widgetRes.scope_note) {
      const pill = document.createElement("span");
      pill.className = "pill p-b";
      pill.textContent = String(widgetRes.scope_note);
      metaWrap.appendChild(pill);
    }
    if (widgetRes.availability && widgetRes.availability.status === "partial") {
      const p2 = document.createElement("span");
      p2.className = "pill p-w";
      p2.textContent = "部分数据已接入";
      metaWrap.appendChild(p2);
    } else if (widgetRes.availability && widgetRes.availability.status === "locked") {
      const p3 = document.createElement("span");
      p3.className = "pill p-n";
      p3.textContent = "待补数/受限";
      metaWrap.appendChild(p3);
    }
    hd.appendChild(metaWrap);
    card.appendChild(hd);

    const body = document.createElement("div");
    const isChart = !["kpi_strip", "data_table", "locked"].includes(
      (widgetRes.payload && widgetRes.payload.kind) || ""
    );
    body.className = isChart ? "ch" : "mod-widget-body";
    card.appendChild(body);

    const hint = widgetRes.availability && widgetRes.availability.unlock_hint;
    if (
      hint &&
      widgetRes.availability &&
      widgetRes.availability.status !== "ready" &&
      widgetRes.payload &&
      widgetRes.payload.kind !== "locked"
    ) {
      const tip = document.createElement("div");
      tip.className = "card-foot";
      tip.textContent = String(hint);
      card.appendChild(tip);
    }

    return { card, body };
  }

  function mountWidget(bodyEl, widgetRes) {
    const payload = widgetRes.payload || { kind: "locked", reason: "组件载荷缺失" };
    const fn = RENDERERS[payload.kind];
    if (!fn) {
      W().renderLockedCard(bodyEl, {
        reason: `暂不支持的组件类型：${String(payload.kind || "unknown")}`,
        unlock_hint: "请联系管理员升级驾驶舱渲染器",
      });
      return;
    }
    fn(bodyEl, payload);
  }

  function renderModuleEnvelope(container, envelope, opts) {
    const options = opts || {};
    const mod = envelope.module || {};
    const root = document.createElement("div");
    root.className = "mod-view";

    if (!options.previewMode) {
      const head = document.createElement("div");
      head.className = "mod-banner";

      const left = document.createElement("div");
      const titleRow = document.createElement("div");
      titleRow.className = "mod-title-row";
      const h2 = document.createElement("h2");
      h2.textContent = String(mod.title || "自定义模块");
      titleRow.appendChild(h2);

      const stBadge = document.createElement("span");
      stBadge.className = `pill ${mod.status === "published" ? "p-g" : "p-w"}`;
      stBadge.textContent = STATUS_LABELS[mod.status] || String(mod.status || "");
      titleRow.appendChild(stBadge);

      const verBadge = document.createElement("span");
      verBadge.className = "pill p-n";
      verBadge.textContent = `v${Number(mod.spec_version || 1)}`;
      titleRow.appendChild(verBadge);

      if (mod.visibility_scope === "role_shared" && Array.isArray(mod.allowed_roles) && mod.allowed_roles.length) {
        const rBadge = document.createElement("span");
        rBadge.className = "pill p-b";
        rBadge.textContent = `可见岗位：${mod.allowed_roles.map((r) => ROLE_LABELS[r] || r).join("、")}`;
        titleRow.appendChild(rBadge);
      }
      left.appendChild(titleRow);

      if (mod.subtitle) {
        const sub = document.createElement("p");
        sub.className = "mod-subtitle";
        sub.textContent = String(mod.subtitle);
        left.appendChild(sub);
      }
      head.appendChild(left);

      if (options.actions && options.actions.length) {
        const actBar = document.createElement("div");
        actBar.className = "mod-actions";
        options.actions.forEach((act) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = act.primary ? "btn-primary" : "btn-ghost";
          btn.textContent = String(act.label || "");
          btn.addEventListener("click", act.onClick);
          actBar.appendChild(btn);
        });
        head.appendChild(actBar);
      }
      root.appendChild(head);
    }

    if (Array.isArray(envelope.role_diff_notes) && envelope.role_diff_notes.length) {
      const noteBox = document.createElement("div");
      noteBox.className = "so mod-notes";
      envelope.role_diff_notes.forEach((line) => {
        const p = document.createElement("div");
        p.textContent = `• ${String(line)}`;
        noteBox.appendChild(p);
      });
      root.appendChild(noteBox);
    }

    const widgets = envelope.widgets || [];
    const grouped = [];
    const bySection = new Map();
    widgets.forEach((w) => {
      if (!bySection.has(w.section_id)) {
        const entry = { id: w.section_id, title: w.section_title || "核心内容", items: [] };
        bySection.set(w.section_id, entry);
        grouped.push(entry);
      }
      bySection.get(w.section_id).items.push(w);
    });

    const mountQueue = [];
    grouped.forEach((sec, idx) => {
      const secHead = document.createElement("div");
      secHead.className = "sec-t";
      const layer = document.createElement("span");
      layer.className = "layer";
      layer.textContent = `M${idx + 1}`;
      secHead.appendChild(layer);
      secHead.appendChild(document.createTextNode(String(sec.title)));
      root.appendChild(secHead);

      const grid = document.createElement("div");
      grid.className = "mod-grid-12";
      sec.items.forEach((w) => {
        const { card, body } = buildWidgetCard(w);
        grid.appendChild(card);
        mountQueue.push({ body, w });
      });
      root.appendChild(grid);
    });

    container.replaceChildren(root);
    // 挂入真实 DOM 后再初始化 ECharts，确保容器宽度准确
    mountQueue.forEach(({ body, w }) => mountWidget(body, w));
  }

  global.SMBModuleRenderer = {
    ROLE_LABELS,
    STATUS_LABELS,
    renderModuleEnvelope,
  };
})(window);
