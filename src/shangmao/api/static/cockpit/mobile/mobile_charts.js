/* 商贸Bot 移动端窄屏可视化引擎（375px–430px 专属离线 ECharts + 纯 DOM 零 innerHTML） */
(function (global) {
  "use strict";

  const UI = () => global.SMBMobileUI;
  const LIGHT_THEME = {
    brand: "#3b5bff",
    brand2: "#4f6bff",
    blue: "#2563eb",
    sky: "#0284c7",
    grn: "#059669",
    org: "#d97706",
    yel: "#b45309",
    red: "#dc2626",
    ink: "#0f172a",
    sub: "#475569",
    mute: "#64748b",
    line: "#e2e8f0",
    gridLine: "#eef2f6",
    cardBg: "#ffffff",
    tooltipBg: "#ffffff",
    surfaceSubtle: "#f8f9fc",
    orgBg: "#fffbeb",
    redBg: "#fef2f2",
  };
  const DARK_THEME = {
    brand: "#6366f1",
    brand2: "#818cf8",
    blue: "#60a5fa",
    sky: "#38bdf8",
    grn: "#34d399",
    org: "#fbbf24",
    yel: "#facc15",
    red: "#f87171",
    ink: "#f1f5f9",
    sub: "#cbd5e1",
    mute: "#94a3b8",
    line: "rgba(255,255,255,0.12)",
    gridLine: "rgba(255,255,255,0.07)",
    cardBg: "#111827",
    tooltipBg: "#182135",
    surfaceSubtle: "#182135",
    orgBg: "rgba(245,158,11,0.18)",
    redBg: "rgba(239,68,68,0.16)",
  };
  const THEME = Object.assign({}, LIGHT_THEME);

  function isDarkMode() {
    try {
      return (
        typeof document !== "undefined" &&
        document.documentElement &&
        document.documentElement.getAttribute("data-theme") === "dark"
      );
    } catch (_e) {
      return false;
    }
  }

  function syncTheme() {
    Object.assign(THEME, isDarkMode() ? DARK_THEME : LIGHT_THEME);
    return THEME;
  }

  const COLORS = [
    "#3b5bff",
    "#0ea5e9",
    "#10b981",
    "#f59e0b",
    "#8b5cf6",
    "#ec4899",
    "#14b8a6",
    "#64748b",
  ];

  const ecInstances = new Map();
  let resizeBound = false;

  function hasECharts() {
    return (
      typeof global.echarts !== "undefined" &&
      global.echarts !== null &&
      typeof global.echarts.init === "function"
    );
  }

  function ensureResizeListener() {
    if (resizeBound || typeof global.addEventListener !== "function") return;
    resizeBound = true;
    global.addEventListener("resize", () => {
      ecInstances.forEach((inst) => {
        try {
          if (inst && !inst.isDisposed()) inst.resize();
        } catch (_e) {
          /* ignore */
        }
      });
    });
  }

  function disposeChart(container) {
    if (!container) return;
    const prev = ecInstances.get(container);
    if (prev) {
      try {
        if (!prev.isDisposed()) prev.dispose();
      } catch (_e) {
        /* ignore */
      }
      ecInstances.delete(container);
    }
  }

  function disposeAll() {
    ecInstances.forEach((inst) => {
      try {
        if (inst && !inst.isDisposed()) inst.dispose();
      } catch (_e) {
        /* ignore */
      }
    });
    ecInstances.clear();
  }

  function disposeInside(root) {
    if (!root || typeof root.contains !== "function") return;
    Array.from(ecInstances.entries()).forEach(([host, inst]) => {
      if (host === root || root.contains(host)) {
        try {
          if (inst && !inst.isDisposed()) inst.dispose();
        } catch (_e) {
          /* ignore */
        }
        ecInstances.delete(host);
      }
    });
  }

  function clipChars(str, maxChars) {
    const s = String(str || "").trim();
    if (s.length <= maxChars) return s;
    return `${s.slice(0, Math.max(1, maxChars - 1))}…`;
  }

  /* 智能期间/分类轴标签缩写：保留周号(W44/26W44)与月日(10-15)，绝不把 2026-W44 截成 2026-… */
  function compactPeriodLabels(rawList, fallbackMaxChars) {
    const list = (rawList || []).map((x) => String(x || "").trim());
    const weekYears = new Set();
    list.forEach((s) => {
      const m = /^(\d{4})-W(\d{1,2})$/i.exec(s);
      if (m) weekYears.add(m[1]);
    });
    const multiWeekYear = weekYears.size > 1;
    const maxC = Number(fallbackMaxChars || 6);
    return list.map((s) => {
      const wm = /^(\d{4})-W(\d{1,2})$/i.exec(s);
      if (wm) {
        const wNum = wm[2].padStart(2, "0");
        return multiWeekYear ? `${wm[1].slice(2)}W${wNum}` : `W${wNum}`;
      }
      const dm = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
      if (dm) return `${dm[2]}-${dm[3]}`;
      const ym = /^(\d{4})-(\d{2})$/.exec(s);
      if (ym) return `${ym[1].slice(2)}-${ym[2]}`;
      return clipChars(s, maxC);
    });
  }

  function formatCompactByUnit(val, unit) {
    if (val == null || Number.isNaN(Number(val))) return "待核";
    const nv = Number(val);
    if (unit === "cents") return UI().fmtShortYuan(nv);
    if (unit === "pct" || unit === "%") return `${nv.toFixed(1)}%`;
    if (unit === "days") return `${Math.round(nv)}天`;
    if (unit === "qty") return Number.isInteger(nv) ? String(nv) : nv.toFixed(1);
    if (unit === "count") return Math.abs(nv) >= 10000 ? `${(nv / 10000).toFixed(1)}万` : String(Math.round(nv));
    return String(Math.round(nv * 10) / 10);
  }

  function formatLineByUnit(val, lineUnit) {
    if (val == null || Number.isNaN(Number(val))) return "待核";
    const nv = Number(val);
    if (lineUnit === "cents") return UI().fmtYuan(nv);
    if (lineUnit === "pct" || lineUnit === "%") return `${nv.toFixed(1)}%`;
    if (lineUnit === "days") return `${Math.round(nv * 10) / 10} 天`;
    if (lineUnit === "qty") return Number.isInteger(nv) ? String(nv) : nv.toFixed(1);
    if (lineUnit === "count") return Number.isInteger(nv) ? nv.toLocaleString("zh-CN") : nv.toFixed(1);
    return lineUnit ? `${Number.isInteger(nv) ? nv : nv.toFixed(1)}${lineUnit}` : String(Number.isInteger(nv) ? nv : nv.toFixed(1));
  }

  function axisFormatterForLineUnit(lineUnit) {
    if (lineUnit === "cents") return (v) => UI().fmtShortYuan(Number(v));
    if (lineUnit === "pct" || lineUnit === "%") return (v) => `${Math.round(Number(v))}%`;
    if (lineUnit === "days") return (v) => `${Math.round(Number(v))}天`;
    if (lineUnit === "qty" || lineUnit === "count") return (v) => String(Math.round(Number(v)));
    return (v) => `${Math.round(Number(v))}${lineUnit || ""}`;
  }

  /* ECharts 5 原生 DOM Tooltip 构造器（零 HTML 字符串拼接，杜绝 XSS） */
  function makeTooltipDom(title, rows, subLine) {
    syncTheme();
    const wrap = document.createElement("div");
    wrap.style.fontSize = "12px";
    wrap.style.lineHeight = "1.5";
    wrap.style.maxWidth = "220px";
    wrap.style.whiteSpace = "normal";
    wrap.style.wordBreak = "break-word";
    if (title) {
      const t = document.createElement("div");
      t.style.fontWeight = "700";
      t.style.marginBottom = "3px";
      t.style.color = THEME.ink;
      t.textContent = String(title);
      wrap.appendChild(t);
    }
    if (subLine) {
      const s = document.createElement("div");
      s.style.fontSize = "11px";
      s.style.color = THEME.mute;
      s.style.marginBottom = "3px";
      s.textContent = String(subLine);
      wrap.appendChild(s);
    }
    (rows || []).forEach((r) => {
      const line = document.createElement("div");
      const k = document.createElement("span");
      k.style.color = THEME.sub;
      k.textContent = `${String(r.label || "")}：`;
      const v = document.createElement("strong");
      v.style.color = r.color || THEME.ink;
      v.textContent = String(r.value == null ? "待核" : r.value);
      line.appendChild(k);
      line.appendChild(v);
      wrap.appendChild(line);
    });
    return wrap;
  }

  function baseTooltip(trigger, formatter) {
    syncTheme();
    return {
      trigger: trigger || "axis",
      confine: true,
      backgroundColor: THEME.tooltipBg,
      borderColor: THEME.line,
      borderWidth: 1,
      padding: [7, 10],
      textStyle: { color: THEME.ink, fontSize: 12 },
      extraCssText: isDarkMode()
        ? "box-shadow:0 8px 24px rgba(0,0,0,.45);border-radius:10px;"
        : "box-shadow:0 6px 18px rgba(15,23,42,.12);border-radius:10px;",
      formatter,
    };
  }

  function sanitizeRichText(v) {
    return String(v == null ? "" : v).replace(/[\u0000-\u001f\u007f]/g, "").replace(/[{}]/g, "");
  }

  function hardenEChartOption(option) {
    const opt = Object.assign({}, option || {});
    if (opt.tooltip && typeof opt.tooltip === "object" && typeof opt.tooltip.formatter !== "function") {
      opt.tooltip = Object.assign({}, opt.tooltip, { renderMode: "richText" });
    }
    if (opt.legend && typeof opt.legend === "object" && !Array.isArray(opt.legend)) {
      const leg = Object.assign({}, opt.legend);
      if (typeof leg.formatter !== "function") {
        leg.formatter = (name) => sanitizeRichText(name);
      }
      if (leg.tooltip && typeof leg.tooltip === "object") {
        leg.tooltip = Object.assign({}, leg.tooltip, { renderMode: "richText" });
      }
      opt.legend = leg;
    }
    return opt;
  }

  function mountEChart(container, option, heightPx) {
    syncTheme();
    disposeChart(container);
    container.replaceChildren();
    if (heightPx && container.style) {
      container.style.height = `${heightPx}px`;
    }
    ensureResizeListener();
    const chart = global.echarts.init(container, null, { renderer: "canvas" });
    const safeOpt = hardenEChartOption(option);
    chart.setOption(
      Object.assign(
        {
          textStyle: {
            fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif',
            color: THEME.ink,
          },
          animationDuration: 360,
        },
        safeOpt,
      ),
      true,
    );
    ecInstances.set(container, chart);
    return chart;
  }

  function showEmpty(container, msg) {
    disposeChart(container);
    container.replaceChildren(UI().el("div", "m-empty", msg || "当前筛选下暂无数据"));
  }

  // ── 1. 两行式满宽排行条（手机替代横向柱图，绝不截断长名称）──
  function hbar(container, opts) {
    const rows = (opts && opts.rows) || [];
    if (!rows.length) {
      showEmpty(container, opts && opts.emptyText);
      return;
    }
    const maxRows = Number((opts && opts.maxRows) || 10);
    const fmtVal =
      (opts && opts.formatValue) ||
      ((v, r) => (r && r.pending) || v == null ? "待核" : UI().fmtYuan(v));
    const vals = rows
      .filter((r) => !r.pending && r.value != null && !Number.isNaN(Number(r.value)))
      .map((r) => Math.abs(Number(r.value)));
    const maxV = Math.max(1, ...vals);

    const wrap = UI().el("div", "");
    let expanded = false;
    const listEl = UI().el("div", "m-rank-list");
    const moreBtn = UI().el("button", "m-expand-btn", "");
    moreBtn.type = "button";

    function paint() {
      listEl.replaceChildren();
      const shown = expanded ? rows : rows.slice(0, maxRows);
      shown.forEach((r) => {
        const isPending = Boolean(r.pending) || r.value == null || Number.isNaN(Number(r.value));
        const row = UI().el("div", "m-rank-row");
        const top = UI().el("div", "m-rank-top");
        const nm = UI().el("div", "m-rank-name", String(r.label || "-"));
        nm.title = String(r.label || "");
        if (r.sub_label) {
          nm.appendChild(UI().el("span", "m-rank-sub", String(r.sub_label)));
        }
        const valEl = UI().el(
          "div",
          `m-rank-val${isPending ? " pending" : ""}`,
          isPending ? "待核" : fmtVal(r.value, r),
        );
        top.appendChild(nm);
        top.appendChild(valEl);
        row.appendChild(top);

        const track = UI().el("div", "m-rank-track");
        if (!isPending) {
          const pct = Math.max(2, Math.min(100, (Math.abs(Number(r.value)) / maxV) * 100));
          const fill = UI().el("div", "m-rank-fill");
          fill.style.width = `${pct.toFixed(1)}%`;
          if (Number(r.value) < 0) fill.style.background = THEME.red;
          else if (r.color) fill.style.background = r.color;
          track.appendChild(fill);
        }
        row.appendChild(track);
        listEl.appendChild(row);
      });

      if (rows.length > maxRows) {
        moreBtn.textContent = expanded
          ? `收起排行（仅看前 ${maxRows} 项）`
          : `展开全部排行（共 ${rows.length} 项）`;
        moreBtn.classList.remove("hidden");
      } else {
        moreBtn.classList.add("hidden");
      }
    }

    moreBtn.addEventListener("click", () => {
      expanded = !expanded;
      paint();
    });

    wrap.appendChild(listEl);
    wrap.appendChild(moreBtn);
    paint();
    disposeChart(container);
    container.replaceChildren(wrap);
  }

  // ── 2. 纵向营收流向拆解条（手机端替代桑基图，保留严格守恒校验）──
  function flowBar(container, opts) {
    const stages = (opts && opts.stages) || [];
    if (!stages.length) {
      showEmpty(container, (opts && opts.emptyText) || "当前口径暂不绘制营收流向，请前往财务查看瀑布桥");
      return;
    }
    const wrap = UI().el("div", "m-flow-wrap");
    stages.forEach((st) => {
      const stEl = UI().el("div", "m-flow-stage");
      const hd = UI().el("div", "m-flow-hd");
      hd.appendChild(UI().el("strong", "", st.title || ""));
      hd.appendChild(UI().el("span", "", st.totalText || ""));
      stEl.appendChild(hd);

      const segs = (st.segments || []).filter((s) => Number(s.value || 0) > 0);
      const total = Math.max(
        1,
        st.totalValue != null
          ? Number(st.totalValue)
          : segs.reduce((acc, s) => acc + Number(s.value || 0), 0),
      );

      const stack = UI().el("div", "m-flow-stack");
      const leg = UI().el("div", "m-flow-legend");
      segs.forEach((seg, idx) => {
        const col = seg.color || COLORS[idx % COLORS.length];
        const pct = (Number(seg.value) / total) * 100;
        const bar = UI().el("div", "m-flow-seg");
        bar.style.width = `${Math.max(1.5, pct).toFixed(2)}%`;
        bar.style.background = col;
        stack.appendChild(bar);

        const li = UI().el("div", "m-flow-leg-item");
        const left = UI().el("div", "m-flow-leg-left");
        const sq = UI().el("span", "m-dot-sq");
        sq.style.background = col;
        left.appendChild(sq);
        const nm = UI().el("span", "m-flow-leg-nm", seg.label || "");
        nm.title = seg.label || "";
        left.appendChild(nm);
        li.appendChild(left);
        li.appendChild(
          UI().el("span", "m-flow-leg-val", `${UI().fmtWan(seg.value)} (${pct.toFixed(0)}%)`),
        );
        leg.appendChild(li);
      });
      stEl.appendChild(stack);
      stEl.appendChild(leg);
      wrap.appendChild(stEl);
    });
    disposeChart(container);
    container.replaceChildren(wrap);
  }

  // ── 3. 上环下 2 列图例环形图（解决 375px 右侧图例挤压撞字）──
  function donut(container, opts) {
    const allRows = (opts && opts.rows) || [];
    const items = allRows.filter((x) => x && x.value != null && !Number.isNaN(Number(x.value)) && Number(x.value) > 0);
    const hasNonPos = allRows.some((x) => x && x.value != null && !Number.isNaN(Number(x.value)) && Number(x.value) < 0);
    if (!items.length) {
      showEmpty(container, opts && opts.emptyText);
      return;
    }
    const unit = (opts && opts.unit) || "";
    const total = items.reduce((a, b) => a + Number(b.value || 0), 0);
    const fmtVal =
      (opts && opts.formatValue) ||
      (unit ? (v) => UI().formatByUnit(v, unit, false) : (v) => String(Math.round(Number(v || 0))));
    const centerTitle = (opts && opts.centerTitle) || "合计";
    const centerVal =
      opts && opts.centerValue != null
        ? String(opts.centerValue)
        : unit === "cents"
          ? UI().fmtWan(total)
          : unit
            ? UI().formatByUnit(total, unit, false)
            : String(Math.round(total));

    const wrap = UI().el("div", "");
    const chartHost = UI().el("div", "m-donut-chart");
    const leg = UI().el("div", "m-donut-legend");

    items.forEach((it, idx) => {
      const col = it.color || COLORS[idx % COLORS.length];
      const pct = total > 0 ? ((Number(it.value) / total) * 100).toFixed(1) : "0.0";
      const li = UI().el("div", "m-flow-leg-item");
      const left = UI().el("div", "m-flow-leg-left");
      const sq = UI().el("span", "m-dot-sq");
      sq.style.background = col;
      left.appendChild(sq);
      const nm = UI().el("span", "m-flow-leg-nm", String(it.label || ""));
      nm.title = String(it.label || "");
      left.appendChild(nm);
      li.appendChild(left);
      li.appendChild(UI().el("span", "m-flow-leg-val", `${pct}%`));
      li.addEventListener("click", () => {
        UI().showToast(`${it.label}：${fmtVal(it.value)}（${pct}%）`);
      });
      leg.appendChild(li);
    });

    wrap.appendChild(chartHost);
    wrap.appendChild(leg);
    if (hasNonPos) {
      wrap.appendChild(UI().el("div", "m-card-foot", "注：环形图仅按正值项绘制占比，冲减/负值项请以指标卡合计为准。"));
    }
    disposeInside(container);
    container.replaceChildren(wrap);

    if (hasECharts()) {
      mountEChart(
        chartHost,
        {
          tooltip: baseTooltip("item", (p) =>
            makeTooltipDom(p.name, [
              { label: "数值", value: fmtVal(p.value), color: THEME.brand },
              { label: "占比", value: `${p.percent}%`, color: THEME.ink },
            ]),
          ),
          title: {
            text: centerVal,
            subtext: centerTitle,
            left: "50%",
            top: "37%",
            textAlign: "center",
            textStyle: { fontSize: 16, fontWeight: 800, color: THEME.ink },
            subtextStyle: { fontSize: 11, color: THEME.mute },
          },
          series: [
            {
              type: "pie",
              radius: ["54%", "80%"],
              center: ["50%", "50%"],
              avoidLabelOverlap: true,
              itemStyle: { borderRadius: 5, borderColor: THEME.cardBg, borderWidth: 2 },
              label: { show: false },
              data: items.map((it, idx) => ({
                name: String(it.label),
                value: Number(it.value),
                itemStyle: { color: it.color || COLORS[idx % COLORS.length] },
              })),
            },
          ],
        },
        175,
      );
    }
  }

  // ── 4. 窄屏双轴柱线图（自动抽稀 X 轴，图例置顶，零溢出；严禁把待核 null 画成 0）──
  function barLine(container, opts) {
    const rawRows = (opts && opts.rows) || [];
    if (!rawRows.length) {
      showEmpty(container, (opts && opts.emptyText) || "当前筛选下暂无趋势数据");
      return;
    }
    if (!hasECharts()) {
      showEmpty(container, "图表组件加载中");
      return;
    }
    syncTheme();

    const barName = (opts && opts.barName) || "销售额";
    const lineName = (opts && opts.lineName) || "单数";
    const barFmt = (opts && opts.formatBar) || UI().fmtYuan;
    const barAxisFmt = (opts && opts.barShort) || ((v) => UI().fmtShortYuan(v));
    const lineUnit = (opts && opts.lineUnit) || "";
    const lineColor = (opts && opts.lineColor) || THEME.org;
    const hasLine = rawRows.some((r) => r.lineValue != null && !Number.isNaN(Number(r.lineValue)));

    const labels = compactPeriodLabels(
      rawRows.map((r) => r.label || ""),
      6,
    );
    const rotate = labels.length > 5 ? 28 : 0;

    // 严守「待核 ≠ 0」红线：barValue 为 null/NaN 时在 ECharts data 中保留 null（绝不兜底 0），
    // 并以 markPoint 明确标注「待核」。
    const pendingPoints = [];
    const barData = rawRows.map((r, idx) => {
      if (r.barValue == null || r.barValue === "" || Number.isNaN(Number(r.barValue))) {
        pendingPoints.push({ coord: [idx, 0], value: "待核" });
        return null;
      }
      return Number(r.barValue);
    });
    const allBarsPending = pendingPoints.length === rawRows.length;

    const lineSeries = {
      name: lineName,
      type: "line",
      yAxisIndex: 1,
      smooth: true,
      symbol: "circle",
      symbolSize: 5,
      lineStyle: { color: lineColor, width: 2 },
      itemStyle: { color: lineColor },
      data: rawRows.map((r) =>
        r.lineValue == null || r.lineValue === "" || Number.isNaN(Number(r.lineValue))
          ? null
          : Number(r.lineValue),
      ),
    };
    if (opts && opts.markLineY != null) {
      const mlColor = opts.markLineColor || THEME.mute;
      lineSeries.markLine = {
        silent: true,
        symbol: "none",
        lineStyle: { color: mlColor, type: "dashed", width: 1.1 },
        label: {
          show: true,
          position: "insideEndTop",
          formatter:
            opts.markLineLabel || formatLineByUnit(Number(opts.markLineY), lineUnit),
          color: mlColor,
          fontSize: 10,
        },
        data: [{ yAxis: Number(opts.markLineY) }],
      };
    }

    const barSeries = {
      name: barName,
      type: "bar",
      barMaxWidth: 22,
      itemStyle: { color: THEME.brand2, borderRadius: [4, 4, 0, 0] },
      data: barData,
    };
    if (pendingPoints.length > 0) {
      barSeries.markPoint = {
        symbol: "roundRect",
        symbolSize: [32, 17],
        symbolOffset: [0, -10],
        silent: true,
        itemStyle: {
          color: THEME.orgBg,
          borderColor: THEME.org,
          borderWidth: 1,
        },
        label: {
          show: true,
          color: THEME.org,
          fontSize: 9.5,
          fontWeight: 700,
          formatter: "待核",
        },
        data: pendingPoints,
      };
    }

    const series = [barSeries];
    if (hasLine) series.push(lineSeries);

    const wrap = UI().el("div", "");
    const chartBox = UI().el("div", "");
    wrap.appendChild(chartBox);
    if (pendingPoints.length > 0) {
      wrap.appendChild(
        UI().el(
          "div",
          "m-card-foot",
          `共有 ${pendingPoints.length} 个时段缺少完整售后/口径依据，图中标「待核」且绝不按 0 估算。`,
        ),
      );
    }
    disposeInside(container);
    container.replaceChildren(wrap);

    const leftAxis = {
      type: "value",
      splitNumber: 4,
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: THEME.gridLine } },
      axisLabel: { color: THEME.sub, fontSize: 10, formatter: barAxisFmt },
    };
    if (allBarsPending) {
      leftAxis.min = 0;
      leftAxis.max = 100;
      leftAxis.axisLabel = { show: false };
    }

    mountEChart(
      chartBox,
      {
        tooltip: baseTooltip("axis", (params) => {
          const list = Array.isArray(params) ? params : [params];
          const idx = list[0] ? list[0].dataIndex : 0;
          const raw = rawRows[idx] || {};
          const lines = [
            {
              label: barName,
              value:
                raw.barValue == null || raw.barValue === "" || Number.isNaN(Number(raw.barValue))
                  ? "待核（缺依据，不按 0 算）"
                  : barFmt(raw.barValue),
              color: THEME.brand,
            },
          ];
          if (hasLine) {
            lines.push({
              label: lineName,
              value: formatLineByUnit(raw.lineValue, lineUnit),
              color: lineColor,
            });
          }
          return makeTooltipDom(raw.fullLabel || raw.label || "", lines, raw.subtitle || "");
        }),
        legend: {
          top: 0,
          left: "center",
          itemWidth: 10,
          itemHeight: 8,
          textStyle: { fontSize: 11, color: THEME.sub },
        },
        grid: { left: 6, right: 6, top: 30, bottom: rotate ? 10 : 6, containLabel: true },
        xAxis: {
          type: "category",
          data: labels,
          axisLine: { lineStyle: { color: THEME.line } },
          axisTick: { show: false },
          axisLabel: {
            color: THEME.sub,
            fontSize: 10,
            rotate,
            interval: labels.length > 10 ? "auto" : 0,
          },
        },
        yAxis: [
          leftAxis,
          {
            type: "value",
            show: hasLine,
            splitNumber: 4,
            axisLine: { show: false },
            axisTick: { show: false },
            splitLine: { show: false },
            axisLabel: {
              color: THEME.sub,
              fontSize: 10,
              formatter: axisFormatterForLineUnit(lineUnit),
            },
          },
        ],
        series,
      },
      (opts && opts.height) || 230,
    );
  }

  // ── 5. 帕累托 ABC 贡献图（手机端聚焦前 10 核心品 + 中文品名优先）──
  function pareto(container, opts) {
    const rawRows = (opts && opts.rows) || [];
    if (!rawRows.length) {
      showEmpty(container, (opts && opts.emptyText) || "当前筛选下暂无帕累托数据");
      return;
    }
    const hasPos = rawRows.some((r) => r.net_sales_cents != null && Number(r.net_sales_cents) > 0);
    const filtered = hasPos
      ? rawRows.filter((r) => r.net_sales_cents == null || Number(r.net_sales_cents) > 0)
      : rawRows;
    const topRows = filtered.slice(0, 10);
    barLine(container, {
      rows: topRows.map((r) => {
        const cleanName = String(r.product_name || r.label || r.sku || "").trim();
        return {
          label: clipChars(cleanName, 5),
          fullLabel: cleanName,
          subtitle: r.sku && String(r.sku) !== cleanName ? `条码：${r.sku}` : "",
          barValue: r.net_sales_cents,
          lineValue: r.cum_share_pct,
        };
      }),
      barName: "净销售额",
      lineName: "累计占比",
      lineUnit: "%",
      lineColor: THEME.org,
      markLineY: 80,
      markLineColor: THEME.mute,
      markLineLabel: "80%核心线",
      formatBar: UI().fmtYuan,
      height: (opts && opts.height) || 235,
    });
  }

  // ── 6. 窄屏损益瀑布桥（精确跨零、0 增量灰线、缺成本标待核）──
  function waterfall(container, opts) {
    syncTheme();
    const steps = (opts && opts.rows) || [];
    if (!steps.length) {
      showEmpty(container, (opts && opts.emptyText) || "暂无损益瀑布数据");
      return;
    }
    if (!hasECharts()) {
      showEmpty(container, "图表组件加载中");
      return;
    }
    syncTheme();
    let running = 0;
    const labels = steps.map((s) => clipChars(s.displayLabel || s.label || "", 6));
    const meta = [];
    const customData = [];

    steps.forEach((s, idx) => {
      const disp = String(s.displayLabel || s.label || "");
      if (s.pending || s.value == null || Number.isNaN(Number(s.value))) {
        meta.push({ label: disp, pending: true, value: null, kind: 2 });
        customData.push({ value: [idx, 0, 0, 0, 2] });
        return;
      }
      const val = Number(s.value || 0);
      if (s.total) {
        running = val;
        const low = Math.min(0, val);
        const high = Math.max(0, val);
        meta.push({ label: disp, pending: false, value: val, kind: 0 });
        customData.push({ value: [idx, low, high, val, 0] });
        return;
      }
      const start = running;
      running += val;
      const low = Math.min(start, running);
      const high = Math.max(start, running);
      const kind = val === 0 ? 3 : val > 0 ? 1 : -1;
      meta.push({ label: disp, pending: false, value: val, kind });
      customData.push({ value: [idx, low, high, val, kind] });
    });

    const numericVals = meta.filter((m) => !m.pending && m.value != null).map((m) => m.value);
    const allNonPositive = numericVals.length > 0 && numericVals.every((v) => v <= 0);

    mountEChart(
      container,
      {
        tooltip: baseTooltip("axis", (params) => {
          const list = Array.isArray(params) ? params : [params];
          const idx = list[0] ? list[0].dataIndex : 0;
          const m = meta[idx];
          if (!m) return makeTooltipDom("", []);
          if (m.pending) {
            return makeTooltipDom(m.label, [{ label: "金额", value: "待核（缺依据）", color: THEME.mute }]);
          }
          const col = m.kind === 3 ? THEME.mute : m.value < 0 ? THEME.red : m.kind === 0 ? THEME.brand : THEME.grn;
          return makeTooltipDom(m.label, [{ label: "金额", value: UI().fmtYuan(m.value), color: col }]);
        }),
        grid: { left: 6, right: 8, top: 28, bottom: 10, containLabel: true },
        xAxis: {
          type: "category",
          data: labels,
          axisLine: { lineStyle: { color: THEME.line } },
          axisTick: { show: false },
          axisLabel: {
            color: THEME.sub,
            fontSize: 10,
            interval: 0,
            rotate: labels.length > 4 ? 26 : 0,
          },
        },
        yAxis: {
          type: "value",
          splitNumber: 4,
          axisLine: { show: false },
          axisTick: { show: false },
          splitLine: { lineStyle: { color: THEME.gridLine } },
          axisLabel: { color: THEME.sub, fontSize: 10, formatter: (v) => UI().fmtShortYuan(v) },
        },
        series: [
          {
            name: "损益构成",
            type: "custom",
            encode: { x: 0, y: [1, 2] },
            data: customData,
            renderItem: (_params, api) => {
              const idx = api.value(0);
              const low = api.value(1);
              const high = api.value(2);
              const val = api.value(3);
              const kind = api.value(4);
              const bw = Math.min(28, api.size([1, 0])[0] * 0.54);
              const zeroPt = api.coord([idx, 0]);
              const x = zeroPt[0] - bw / 2;

              if (kind === 2) {
                const ph = 18;
                const py = allNonPositive ? zeroPt[1] + 4 : zeroPt[1] - ph;
                const txtY = allNonPositive ? py + ph + 4 : py - 5;
                return {
                  type: "group",
                  children: [
                    {
                      type: "rect",
                      shape: { x, y: py, width: bw, height: ph, r: 3 },
                      style: { fill: THEME.surfaceSubtle, stroke: THEME.mute, lineWidth: 1, lineDash: [3, 2] },
                    },
                    {
                      type: "text",
                      style: {
                        x: zeroPt[0],
                        y: txtY,
                        text: "待核",
                        textAlign: "center",
                        textVerticalAlign: allNonPositive ? "top" : "bottom",
                        fill: THEME.mute,
                        font: "10px sans-serif",
                      },
                    },
                  ],
                };
              }
              if (kind === 3) {
                const zPt = api.coord([idx, high]);
                return {
                  type: "group",
                  children: [
                    {
                      type: "rect",
                      shape: { x, y: zPt[1] - 1, width: bw, height: 2, r: 1 },
                      style: { fill: "#94a3b8" },
                    },
                    {
                      type: "text",
                      style: {
                        x: zeroPt[0],
                        y: zPt[1] - 5,
                        text: "0",
                        textAlign: "center",
                        textVerticalAlign: "bottom",
                        fill: THEME.mute,
                        font: "10px sans-serif",
                      },
                    },
                  ],
                };
              }
              const topPt = api.coord([idx, high]);
              const botPt = api.coord([idx, low]);
              const y = Math.min(topPt[1], botPt[1]);
              const h = Math.max(3, Math.abs(botPt[1] - topPt[1]));
              const fillColor = kind === 0 ? (val < 0 ? THEME.red : THEME.brand) : kind > 0 ? THEME.grn : THEME.red;
              const txt = kind === 0 ? UI().fmtShortYuan(val) : (val > 0 ? "+" : "") + UI().fmtShortYuan(val);
              const isNeg = val < 0;
              return {
                type: "group",
                children: [
                  { type: "rect", shape: { x, y, width: bw, height: h, r: 3 }, style: { fill: fillColor } },
                  {
                    type: "text",
                    style: {
                      x: zeroPt[0],
                      y: isNeg ? y + h + 4 : y - 4,
                      text: txt,
                      textAlign: "center",
                      textVerticalAlign: isNeg ? "top" : "bottom",
                      fill: isNeg ? THEME.red : kind === 0 ? THEME.brand : THEME.grn,
                      font: "600 10px sans-serif",
                    },
                  },
                ],
              };
            },
          },
        ],
      },
      (opts && opts.height) || 245,
    );
  }

  // ── 7. 履约四段对照（复用两行满宽条，待核明确标注）──
  function funnelCompare(container, opts) {
    const items = (opts && opts.rows) || [];
    hbar(container, {
      rows: items.map((x) => ({
        label: x.label,
        value: x.value,
        pending: x.value == null || Boolean(x.pending),
        color: x.value == null ? "#94a3b8" : THEME.blue,
      })),
      formatValue: (v, r) => (r.pending || v == null ? "待核" : String(v)),
      emptyText: (opts && opts.emptyText) || "暂无履约对照数据",
    });
  }

  // ── 8. 选项 3A 四象限：默认「4 象限胶囊 + 分组榜单」，右上角一键切「散点图」──
  function quadrantSection(container, opts) {
    const rawRows = (opts && opts.rows) || [];
    const rows = rawRows.filter(
      (r) => r.x != null && r.y != null && !Number.isNaN(Number(r.x)) && !Number.isNaN(Number(r.y)),
    );
    if (!rows.length) {
      showEmpty(container, (opts && opts.emptyText) || "缺少完整指标依据，象限待核");
      return;
    }

    const qLabels =
      Array.isArray(opts && opts.quadLabels) && opts.quadLabels.length >= 4
        ? opts.quadLabels
        : ["明星核心", "高潜培育", "走量低效", "待核收缩"];
    const qColors = (() => {
      syncTheme();
      return [THEME.grn, THEME.blue, THEME.org, THEME.red];
    })();
    const xUnit = (opts && opts.xUnit) || "";
    const yUnit = (opts && opts.yUnit) || "";
    const fmtX = (opts && opts.formatX) || (xUnit ? (v) => UI().formatByUnit(v, xUnit, false) : (v) => String(v));
    const fmtY = (opts && opts.formatY) || (yUnit ? (v) => UI().formatByUnit(v, yUnit, false) : (v) => String(v));
    const xAxisFmt = xUnit
      ? UI().axisFormatterForUnit(xUnit)
      : fmtX === UI().fmtYuan
        ? (v) => UI().fmtShortYuan(v)
        : (v) => String(v);
    const yAxisFmt = yUnit
      ? UI().axisFormatterForUnit(yUnit)
      : fmtY === UI().fmtYuan
        ? (v) => UI().fmtShortYuan(v)
        : (v) => String(v);
    const xLabel = (opts && opts.xLabel) || "X";
    const yLabel = (opts && opts.yLabel) || "Y";
    const defaultRows = Number((opts && opts.defaultRows) || 6);

    const groups = new Map();
    qLabels.forEach((q) => groups.set(q, []));
    const pendingList = [];
    rows.forEach((r) => {
      if (groups.has(r.quadrant)) groups.get(r.quadrant).push(r);
      else pendingList.push(r);
    });
    if (pendingList.length) groups.set("待核 / 边界", pendingList);

    const activeKeys = Array.from(groups.keys());
    let selectedQuad = activeKeys.find((k) => (groups.get(k) || []).length > 0) || activeKeys[0];
    let mode = "list"; // 选项 3A：默认先看分组榜单

    const wrap = UI().el("div", "");
    const barRow = UI().el("div", "m-list-toolbar");
    const modeHint = UI().el("span", "", "点选下方象限直接查看对应名单");
    const toggleBtn = UI().el("button", "m-btn m-btn-ghost m-btn-sm", "切换看散点图");
    toggleBtn.type = "button";
    barRow.appendChild(modeHint);
    barRow.appendChild(toggleBtn);
    wrap.appendChild(barRow);

    const pillsGrid = UI().el("div", "m-quad-pills");
    const contentHost = UI().el("div", "");
    wrap.appendChild(pillsGrid);
    wrap.appendChild(contentHost);

    function renderPills() {
      pillsGrid.replaceChildren();
      activeKeys.forEach((qk, idx) => {
        const cnt = (groups.get(qk) || []).length;
        const col = idx < 4 ? qColors[idx] : "#94a3b8";
        const btn = UI().el("button", `m-quad-pill${qk === selectedQuad ? " on" : ""}`);
        btn.type = "button";
        const lbl = UI().el("span", "m-quad-pill-lbl");
        const sq = UI().el("span", "m-dot-sq");
        sq.style.background = col;
        lbl.appendChild(sq);
        lbl.appendChild(document.createTextNode(qk));
        btn.appendChild(lbl);
        btn.appendChild(UI().el("span", "m-quad-pill-cnt", String(cnt)));
        btn.addEventListener("click", () => {
          selectedQuad = qk;
          if (mode === "list") paintContent();
          renderPills();
        });
        pillsGrid.appendChild(btn);
      });
    }

    function paintContent() {
      disposeInside(contentHost);
      contentHost.replaceChildren();
      if (mode === "list") {
        pillsGrid.classList.remove("hidden");
        modeHint.textContent = "点选下方象限直接查看对应名单";
        toggleBtn.textContent = "切换看散点图";
        const list = (groups.get(selectedQuad) || []).slice().sort((a, b) => Number(b.x || 0) - Number(a.x || 0));
        contentHost.appendChild(
          UI().makeExpandableList(
            list,
            (item) =>
              UI().makeBizCard({
                title: item.fullLabel || item.label || "-",
                sub: item.subtitle || "",
                badge: {
                  text: item.quadrant || "待核",
                  cls:
                    item.quadrant === qLabels[0]
                      ? "p-g"
                      : item.quadrant === qLabels[1]
                        ? "p-b"
                        : item.quadrant === qLabels[2]
                          ? "p-o"
                          : "p-r",
                },
                metrics: [
                  { k: xLabel, v: fmtX(item.x) },
                  { k: yLabel, v: fmtY(item.y) },
                ],
              }),
            { defaultRows, emptyText: `「${selectedQuad}」当前暂无条目` },
          ),
        );
        return;
      }

      // 窄屏散点图态
      pillsGrid.classList.add("hidden");
      modeHint.textContent = "轻触圆点查看明细，气泡大小代表覆盖广度";
      toggleBtn.textContent = "返回分组榜单";
      const chartBox = UI().el("div", "m-chart-box tall");
      contentHost.appendChild(chartBox);
      if (!hasECharts()) {
        showEmpty(chartBox, "图表组件加载中");
        return;
      }

      const maxSize = Math.max(1, ...rows.map((r) => Math.max(0, Number(r.size || 0))));
      const series = qLabels.map((ql, idx) => ({
        name: ql,
        type: "scatter",
        data: (groups.get(ql) || []).map((r) => ({
          value: [Number(r.x), Number(r.y), Math.max(0, Number(r.size || 0))],
          _raw: r,
        })),
        symbolSize: (val) => 7 + Math.sqrt(Math.max(0, Number(val[2] || 0)) / maxSize) * 10,
        itemStyle: { color: qColors[idx], opacity: 0.85, borderColor: THEME.cardBg, borderWidth: 1 },
      }));
      if (pendingList.length) {
        series.push({
          name: "待核",
          type: "scatter",
          symbol: "diamond",
          data: pendingList.map((r) => ({
            value: [Number(r.x), Number(r.y), Math.max(0, Number(r.size || 0))],
            _raw: r,
          })),
          symbolSize: 8,
          itemStyle: { color: "#94a3b8", opacity: 0.8 },
        });
      }
      const markLines = [];
      if (opts && opts.xMedian != null && !Number.isNaN(Number(opts.xMedian))) {
        markLines.push({ xAxis: Number(opts.xMedian), label: { show: false } });
      }
      if (opts && opts.yMedian != null && !Number.isNaN(Number(opts.yMedian))) {
        markLines.push({ yAxis: Number(opts.yMedian), label: { show: false } });
      }
      if (markLines.length) {
        const anchor = series.find((s) => s.data.length) || series[0];
        anchor.markLine = {
          silent: true,
          symbol: "none",
          lineStyle: { color: "#94a3b8", type: "dashed", width: 1 },
          data: markLines,
        };
      }

      mountEChart(
        chartBox,
        {
          tooltip: baseTooltip("item", (p) => {
            const r = p.data && p.data._raw;
            if (!r) return makeTooltipDom("", []);
            return makeTooltipDom(
              `${r.fullLabel || r.label} (${r.quadrant || "待核"})`,
              [
                { label: xLabel, value: fmtX(r.x), color: THEME.brand },
                { label: yLabel, value: fmtY(r.y), color: THEME.ink },
              ],
              r.subtitle || "",
            );
          }),
          legend: {
            top: 0,
            left: "center",
            itemWidth: 8,
            itemHeight: 8,
            textStyle: { fontSize: 10.5, color: THEME.sub },
          },
          grid: { left: 8, right: 12, top: 44, bottom: 26, containLabel: true },
          xAxis: {
            type: "value",
            splitNumber: 3,
            name: xLabel,
            nameLocation: "middle",
            nameGap: 20,
            nameTextStyle: { fontSize: 10, color: THEME.sub },
            axisLine: { lineStyle: { color: THEME.line } },
            splitLine: { lineStyle: { color: THEME.gridLine } },
            axisLabel: {
              fontSize: 10,
              color: THEME.sub,
              formatter: xAxisFmt,
            },
          },
          yAxis: {
            type: "value",
            splitNumber: 4,
            axisLine: { show: false },
            splitLine: { lineStyle: { color: THEME.gridLine } },
            axisLabel: {
              fontSize: 10,
              color: THEME.sub,
              formatter: yAxisFmt,
            },
          },
          series,
        },
        260,
      );
    }

    toggleBtn.addEventListener("click", () => {
      mode = mode === "list" ? "scatter" : "list";
      paintContent();
    });

    renderPills();
    paintContent();
    disposeInside(container);
    container.replaceChildren(wrap);
  }

  // ── 9. 紧凑热力矩阵卡（左列固定 + 局部可滑 + 顶部下滑预警胶囊，整页 0 溢出）──
  function heatmapCard(container, opts) {
    syncTheme();
    const rawRows = (opts && opts.rows) || [];
    const cols = (opts && opts.cols) || [];
    if (!rawRows.length || !cols.length) {
      showEmpty(container, (opts && opts.emptyText) || "当前筛选下暂无热力数据");
      return;
    }

    const kept = rawRows.filter((r) =>
      (r.values_cents || r.values || []).some((v) => v == null || Number(v) !== 0),
    );
    const rows = kept.length ? kept : rawRows;
    const unit = (opts && opts.unit) || "cents";
    const defaultCols = 6;
    const defaultRows = Number((opts && opts.defaultRows) || 8);

    const wrap = UI().el("div", "");

    // 顶部连续下滑红标签
    const streaks = rows.filter((r) => Number(r.consecutive_drop_weeks || 0) > 0);
    if (streaks.length) {
      const sBar = UI().el("div", "m-heat-streak");
      streaks.slice(0, 6).forEach((r) => {
        sBar.appendChild(UI().makePill(`${r.name} 连续下滑 ${r.consecutive_drop_weeks} 周`, "p-r"));
      });
      wrap.appendChild(sBar);
    }

    let showAllCols = cols.length <= defaultCols;
    let showAllRows = rows.length <= defaultRows;

    const toolbar = UI().el("div", "m-list-toolbar");
    const infoSpan = UI().el("span", "", "");
    const colToggle = UI().el("button", "m-btn m-btn-ghost m-btn-sm", "");
    colToggle.type = "button";
    toolbar.appendChild(infoSpan);
    if (cols.length > defaultCols) toolbar.appendChild(colToggle);
    wrap.appendChild(toolbar);

    const scrollBox = UI().el("div", "m-heat-scroll");
    const rowBtn = UI().el("button", "m-expand-btn", "");
    rowBtn.type = "button";

    let maxV = 1;
    rows.forEach((r) =>
      (r.values_cents || r.values || []).forEach((v) => {
        if (v != null && !Number.isNaN(Number(v)) && Math.abs(Number(v)) > maxV) {
          maxV = Math.abs(Number(v));
        }
      }),
    );

    function paint() {
      const colStart = showAllCols ? 0 : Math.max(0, cols.length - defaultCols);
      const visCols = cols.slice(colStart);
      const visRows = showAllRows ? rows : rows.slice(0, defaultRows);

      infoSpan.textContent = showAllCols
        ? `共 ${cols.length} 期 · 轻点格子看精确${unit === "cents" ? "金额" : "数值"}`
        : `展示最近 ${visCols.length} / ${cols.length} 期 · 左右轻滑`;
      if (cols.length > defaultCols) {
        colToggle.textContent = showAllCols ? `仅看最近 ${defaultCols} 期` : `展开全部 ${cols.length} 期`;
      }

      const compactHeaders = compactPeriodLabels(visCols, 6);
      const tbl = UI().el("table", "m-heat-table");
      const thead = document.createElement("thead");
      const hr = document.createElement("tr");
      hr.appendChild(UI().el("th", "", "名称"));
      compactHeaders.forEach((lbl, idx) => {
        const th = UI().el("th", "", lbl);
        th.title = String(visCols[idx] || lbl);
        hr.appendChild(th);
      });
      thead.appendChild(hr);
      tbl.appendChild(thead);

      const tbody = document.createElement("tbody");
      visRows.forEach((r) => {
        const tr = document.createElement("tr");
        const nmTd = UI().el("td", "", String(r.name || "-"));
        nmTd.title = String(r.name || "");
        tr.appendChild(nmTd);
        const vals = r.values_cents || r.values || [];
        visCols.forEach((cLabel, j) => {
          const v = vals[colStart + j];
          const td = document.createElement("td");
          const isPending = v == null || Number.isNaN(Number(v));
          const span = UI().el("span", `m-heat-cell${isPending ? " pending" : ""}`);
          if (isPending) {
            span.textContent = "待核";
            span.dataset.cell = "pending";
            span.addEventListener("click", () => {
              UI().showToast(`${r.name} · ${cLabel}：待核（缺依据）`);
            });
          } else {
            const nv = Number(v);
            span.textContent = formatCompactByUnit(nv, unit);
            span.dataset.cell = "value";
            const dark = isDarkMode();
            if (nv < 0) {
              span.style.background = THEME.redBg;
              span.style.color = THEME.red;
            } else if (nv > 0) {
              const ratio = Math.min(1, nv / maxV);
              if (ratio > 0.72) {
                span.style.background = dark ? "#4f46e5" : "#2541d8";
                span.style.color = "#ffffff";
              } else if (ratio > 0.45) {
                span.style.background = dark ? "rgba(99,102,241,0.58)" : "#4f6bff";
                span.style.color = "#ffffff";
              } else if (ratio > 0.2) {
                span.style.background = dark ? "rgba(99,102,241,0.3)" : "#c7d2fe";
                span.style.color = dark ? "#e0e7ff" : "#1e3a8a";
              } else {
                span.style.background = dark ? "rgba(99,102,241,0.16)" : "#eef2ff";
                span.style.color = dark ? "#c7d2fe" : "#3b5bff";
              }
            } else {
              span.style.background = THEME.surfaceSubtle;
              span.style.color = THEME.mute;
            }
            span.addEventListener("click", () => {
              UI().showToast(`${r.name} · ${cLabel}：${UI().formatByUnit(nv, unit, false)}`);
            });
          }
          td.appendChild(span);
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
      });
      tbl.appendChild(tbody);
      scrollBox.replaceChildren(tbl);

      if (rows.length > defaultRows) {
        rowBtn.textContent = showAllRows
          ? `收起行数（仅看前 ${defaultRows} 行）`
          : `展开全部 ${rows.length} 行`;
        rowBtn.classList.remove("hidden");
      } else {
        rowBtn.classList.add("hidden");
      }
    }

    colToggle.addEventListener("click", () => {
      showAllCols = !showAllCols;
      paint();
    });
    rowBtn.addEventListener("click", () => {
      showAllRows = !showAllRows;
      paint();
    });

    wrap.appendChild(scrollBox);
    wrap.appendChild(rowBtn);
    paint();
    disposeInside(container);
    container.replaceChildren(wrap);
  }

  global.SMBMobileCharts = {
    sanitizeRichText,
    makeTooltipDom,
    disposeAll,
    disposeInside,
    hbar,
    flowBar,
    donut,
    barLine,
    pareto,
    waterfall,
    funnelCompare,
    quadrantSection,
    heatmapCard,
  };
})(window);
