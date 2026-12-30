/* 商贸Bot 经营驾驶舱离线可视化引擎（本地 ECharts 5 优先 + 原生 SVG 降级与三态热力图，零外链） */
(function (global) {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";
  const LIGHT_THEME = {
    brand: "#4f46e5",
    brand2: "#4338ca",
    blue: "#3b82f6",
    sky: "#0284c7",
    grn: "#059669",
    org: "#d97706",
    yel: "#ca8a04",
    red: "#e11d48",
    ink: "#0f172a",
    sub: "#475569",
    mute: "#8492a6",
    line: "rgba(15,23,42,0.08)",
    gridLine: "rgba(15,23,42,0.055)",
    surface: "#ffffff",
    surfaceSoft: "#f8fafc",
    tipBg: "#ffffff",
    tipBorder: "rgba(15,23,42,0.10)",
    tipShadow: "0 12px 32px -6px rgba(15,23,42,0.14), 0 2px 6px rgba(15,23,42,0.05)",
    shadowPointer: "rgba(79,70,229,0.055)",
    barStart: "#818cf8",
    barEnd: "#4338ca",
    barTop: "#4f46e5",
    barBot: "#818cf8",
    pendingBg: "#f8fafc",
    pendingStroke: "#cbd5e1",
    heatZeroBg: "#f8fafc",
    heatZeroBorder: "#eef2f6",
    heatZeroText: "#94a3b8",
    heatNegBg: "#fff1f2",
    heatNegBorder: "#fecdd3",
    heatRamp: [
      { bg: "#eef2ff", fg: "#3730a3" },
      { bg: "#c7d2fe", fg: "#312e81" },
      { bg: "#6366f1", fg: "#ffffff" },
      { bg: "#4338ca", fg: "#ffffff" },
    ],
    heatTotBg: "#f4f6fb",
    heatTotBorder: "#e2e8f4",
    heatGrandBg: "#3730a3",
    radarArea: ["#fbfcfe", "#f4f6fb"],
  };
  const DARK_THEME = {
    brand: "#818cf8",
    brand2: "#6366f1",
    blue: "#60a5fa",
    sky: "#38bdf8",
    grn: "#34d399",
    org: "#fbbf24",
    yel: "#facc15",
    red: "#fb7185",
    ink: "#f1f5f9",
    sub: "#94a3b8",
    mute: "#64748b",
    line: "rgba(255,255,255,0.08)",
    gridLine: "rgba(255,255,255,0.055)",
    surface: "#101521",
    surfaceSoft: "#151c2c",
    tipBg: "#0d121d",
    tipBorder: "rgba(255,255,255,0.12)",
    tipShadow: "0 16px 36px rgba(0,0,0,0.62)",
    shadowPointer: "rgba(129,140,248,0.12)",
    barStart: "#4f46e5",
    barEnd: "#818cf8",
    barTop: "#818cf8",
    barBot: "#4f46e5",
    pendingBg: "#141c2c",
    pendingStroke: "#334155",
    heatZeroBg: "#131a28",
    heatZeroBorder: "rgba(255,255,255,0.06)",
    heatZeroText: "#64748b",
    heatNegBg: "rgba(244,63,94,0.16)",
    heatNegBorder: "rgba(251,113,133,0.34)",
    heatRamp: [
      { bg: "rgba(99,102,241,0.18)", fg: "#c7d2fe" },
      { bg: "rgba(99,102,241,0.38)", fg: "#e0e7ff" },
      { bg: "#4f46e5", fg: "#ffffff" },
      { bg: "#6366f1", fg: "#ffffff" },
    ],
    heatTotBg: "#161f32",
    heatTotBorder: "rgba(255,255,255,0.09)",
    heatGrandBg: "#4f46e5",
    radarArea: ["#101521", "#151c2c"],
  };
  const COLORS_LIGHT = [
    "#4f46e5",
    "#3b82f6",
    "#0ea5e9",
    "#14b8a6",
    "#10b981",
    "#d97706",
    "#8b5cf6",
    "#64748b",
  ];
  const COLORS_DARK = [
    "#818cf8",
    "#60a5fa",
    "#38bdf8",
    "#2dd4bf",
    "#34d399",
    "#fbbf24",
    "#a78bfa",
    "#94a3b8",
  ];

  function isDark() {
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

  function getTheme() {
    return isDark() ? DARK_THEME : LIGHT_THEME;
  }

  function getColors() {
    return isDark() ? COLORS_DARK : COLORS_LIGHT;
  }

  function resizeAll() {
    ecInstances.forEach((inst) => {
      try {
        if (inst && !inst.isDisposed()) inst.resize();
      } catch (_e) {
        /* ignore */
      }
    });
  }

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
    const targets = container._ecHost ? [container, container._ecHost] : [container];
    targets.forEach((t) => {
      const prev = ecInstances.get(t);
      if (prev) {
        try {
          if (!prev.isDisposed()) prev.dispose();
        } catch (_e) {
          /* ignore */
        }
        ecInstances.delete(t);
      }
    });
    if (container._ecHost) delete container._ecHost;
  }

  function visualWidth(str) {
    const s = String(str || "");
    let w = 0;
    for (let i = 0; i < s.length; i++) {
      w += s.charCodeAt(i) > 255 ? 11.5 : 6.4;
    }
    return w;
  }

  function clipVisual(str, maxPx) {
    const s = String(str || "");
    if (visualWidth(s) <= maxPx) return s;
    const limit = Math.max(24, maxPx - 10);
    let w = 0;
    let out = "";
    for (let i = 0; i < s.length; i++) {
      const cw = s.charCodeAt(i) > 255 ? 11.5 : 6.4;
      if (w + cw > limit) break;
      out += s[i];
      w += cw;
    }
    return out + "…";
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

  function safeColor(c, fallback) {
    const s = String(c || "").trim();
    if (/^#[0-9a-fA-F]{3,8}$/.test(s) || /^rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)$/.test(s)) {
      return s;
    }
    return fallback || getTheme().brand;
  }

  function sanitizeRichText(v) {
    // 防止用户数据中的花括号或控制字符破坏 ECharts richText/legend 模板语法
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

  function setChildren(el, ...nodes) {
    if (!el) return;
    if (typeof el.replaceChildren === "function") {
      el.replaceChildren(...nodes);
      return;
    }
    if (typeof el.removeChild === "function") {
      while (el.firstChild) el.removeChild(el.firstChild);
    } else if (Array.isArray(el.children)) {
      el.children.length = 0;
    }
    for (const n of nodes) {
      if (n != null && typeof el.appendChild === "function") el.appendChild(n);
    }
  }

  function mountEChart(container, option, minHeight) {
    disposeChart(container);
    setChildren(container);
    if (minHeight && container.style) {
      container.style.height = typeof minHeight === "number" ? `${minHeight}px` : minHeight;
    }
    ensureResizeListener();
    const T = getTheme();
    const chart = global.echarts.init(container, null, { renderer: "canvas" });
    const safeOpt = hardenEChartOption(option);
    chart.setOption(
      Object.assign(
        {
          backgroundColor: "transparent",
          textStyle: {
            fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif',
            color: T.ink,
          },
          animationDuration: 420,
          animationEasing: "cubicOut",
        },
        safeOpt,
      ),
      true,
    );
    ecInstances.set(container, chart);
    return chart;
  }

  function escHtml(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  let tipEl = null;
  function ensureTip() {
    if (!tipEl) {
      tipEl = document.createElement("div");
      tipEl.className = "svg-tip";
      tipEl.style.display = "none";
      document.body.appendChild(tipEl);
    }
    return tipEl;
  }

  function tipB(text, color) {
    const b = document.createElement("b");
    b.textContent = String(text == null ? "" : text);
    if (color) b.style.color = color;
    return b;
  }

  function tipSpan(text, color) {
    const s = document.createElement("span");
    s.textContent = String(text == null ? "" : text);
    if (color) s.style.color = color;
    return s;
  }

  function tipBr() {
    return document.createElement("br");
  }

  function tipText(text) {
    const s = String(text == null ? "" : text);
    if (typeof document.createTextNode === "function") return document.createTextNode(s);
    const span = document.createElement("span");
    span.textContent = s;
    return span;
  }

  function tipNodes(content) {
    const list = Array.isArray(content) ? content : [content];
    return list.flat().filter(Boolean);
  }

  function showTip(evt, content) {
    const t = ensureTip();
    setChildren(t, ...tipNodes(content));
    t.style.display = "block";
    t.style.left = Math.min((global.innerWidth || 1280) - 290, evt.clientX + 14) + "px";
    t.style.top = Math.min((global.innerHeight || 800) - 110, evt.clientY + 14) + "px";
  }

  function hideTip() {
    if (tipEl) tipEl.style.display = "none";
  }

  function fmtYuan(cents) {
    if (cents == null || Number.isNaN(Number(cents))) return "待核";
    const y = Number(cents) / 100;
    return "¥" + y.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtShortYuan(cents) {
    if (cents == null || Number.isNaN(Number(cents))) return "待核";
    const y = Number(cents) / 100;
    if (Math.abs(y) >= 100000000) return (y / 100000000).toFixed(2) + "亿";
    if (Math.abs(y) >= 10000) return (y / 10000).toFixed(1) + "万";
    return y.toFixed(0);
  }

  function fmtWan(cents) {
    if (cents == null || Number.isNaN(Number(cents))) return "待核";
    const y = Number(cents) / 100;
    if (Math.abs(y) >= 10000) return "¥" + (y / 10000).toFixed(2) + "万";
    return fmtYuan(cents);
  }

  function fmtCompactMoney(cents) {
    if (cents == null || Number.isNaN(Number(cents))) {
      return { main: "待核", unit: "", exact: "待核（缺依据）", text: "待核" };
    }
    const y = Number(cents) / 100;
    const exact = fmtYuan(cents);
    const absY = Math.abs(y);
    if (absY >= 100000000) {
      const m = (y / 100000000).toFixed(2);
      return { main: m, unit: "亿", exact, text: `${m}亿` };
    }
    if (absY >= 10000) {
      const m = (y / 10000).toFixed(2);
      return { main: m, unit: "万", exact, text: `${m}万` };
    }
    const isWholeYuan = Math.abs(Math.round(y * 100) % 100) === 0;
    const formatted =
      absY >= 100 && isWholeYuan
        ? "¥" + Math.round(y).toLocaleString("zh-CN")
        : exact;
    return { main: formatted, unit: "", exact, text: formatted };
  }

  function svgEl(tag, attrs, parent) {
    const node = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v != null) node.setAttribute(k, String(v));
    }
    if (parent) parent.appendChild(node);
    return node;
  }

  function mountSvg(container, w, h) {
    disposeChart(container);
    setChildren(container);
    if (container.style) container.style.height = "";
    return svgEl(
      "svg",
      {
        viewBox: `0 0 ${w} ${h}`,
        width: "100%",
        style: `display:block;height:auto;min-width:${Math.min(w, 640)}px;overflow:visible`,
      },
      container,
    );
  }

  function emptyState(container, msg) {
    disposeChart(container);
    if (container && container.style) container.style.height = "";
    const empty = document.createElement("div");
    empty.className = "ch-empty";
    empty.textContent = msg || "暂无可展示数据";
    setChildren(container, empty);
  }

  function bindHover(el, tipFn) {
    el.style.cursor = "pointer";
    el.addEventListener("mousemove", (e) => showTip(e, tipFn()));
    el.addEventListener("mouseleave", hideTip);
  }

  function baseTooltip(trigger) {
    const T = getTheme();
    return {
      trigger: trigger || "axis",
      confine: true,
      backgroundColor: T.tipBg,
      borderColor: T.tipBorder,
      borderWidth: 1,
      padding: [9, 13],
      textStyle: { color: T.ink, fontSize: 12 },
      extraCssText: `box-shadow:${T.tipShadow};border-radius:10px;`,
    };
  }

  function baseAxis() {
    const T = getTheme();
    return {
      axisLine: { lineStyle: { color: T.line } },
      axisTick: { show: false },
      axisLabel: { color: T.sub, fontSize: 11 },
      splitLine: { lineStyle: { color: T.gridLine } },
    };
  }

  function linearGrad(x0, y0, x1, y1, c0, c1) {
    if (hasECharts() && global.echarts.graphic && global.echarts.graphic.LinearGradient) {
      return new global.echarts.graphic.LinearGradient(x0, y0, x1, y1, [
        { offset: 0, color: c0 },
        { offset: 1, color: c1 },
      ]);
    }
    return c1;
  }

  // ── 1. 水平条形排行图 ──
  function hbar(container, opts) {
    const T = getTheme();
    const COLORS = getColors();
    const rawRows = (opts && opts.rows) || [];
    if (!rawRows.length) return emptyState(container, opts && opts.emptyText);
    const maxBars = Math.max(1, Number((opts && opts.maxBars) || 20));
    const rows = rawRows.slice(0, maxBars);

    if (hasECharts()) {
      const rev = rows.slice().reverse();
      const labels = rev.map((r) => String(r.label || ""));
      const seriesData = rev.map((r) => {
        const isPending = Boolean(r.pending) || r.value == null || Number.isNaN(Number(r.value));
        if (isPending) {
          return {
            value: 0,
            _pending: true,
            _raw: r,
            itemStyle: { color: "transparent" },
            label: {
              show: true,
              position: "right",
              distance: 6,
              formatter: "{p|待核（缺依据）}",
              rich: {
                p: {
                  color: T.mute,
                  backgroundColor: T.pendingBg,
                  borderColor: T.pendingStroke,
                  borderWidth: 1,
                  borderType: "dashed",
                  borderRadius: 4,
                  padding: [3, 8],
                  fontSize: 11,
                },
              },
            },
          };
        }
        const val = Number(r.value);
        const valText = opts.formatValue ? opts.formatValue(val, r) : fmtWan(val);
        const barColor =
          val < 0
            ? linearGrad(0, 0, 1, 0, "#fca5a5", T.red)
            : r.color
              ? r.color
              : linearGrad(0, 0, 1, 0, T.barStart, T.barEnd);
        return {
          value: val,
          _pending: false,
          _raw: r,
          _valText: valText,
          itemStyle: {
            color: barColor,
            borderRadius: val < 0 ? [4, 0, 0, 4] : [0, 5, 5, 0],
          },
          label: {
            show: true,
            position: "right",
            formatter: () => valText,
            color: val < 0 ? T.red : T.ink,
            fontSize: 11.5,
            fontWeight: 600,
          },
        };
      });
      const minBarH = Math.max(220, rows.length * 24 + 44);
      const h =
        opts && opts.height
          ? Math.max(Number(opts.height), minBarH)
          : Math.max(240, Math.min(540, rows.length * 30 + 44));
      mountEChart(
        container,
        {
          tooltip: Object.assign(baseTooltip("axis"), {
            axisPointer: { type: "shadow", shadowStyle: { color: T.shadowPointer } },
            formatter: (params) => {
              const p = Array.isArray(params) ? params[0] : params;
              if (!p || !p.data) return "";
              const d = p.data;
              const raw = d._raw || {};
              const name = escHtml(raw.fullLabel || raw.label);
              const sub = raw.subtitle
                ? `<div style="color:${T.mute};font-size:11px;margin-bottom:2px">${escHtml(raw.subtitle)}</div>`
                : "";
              if (d._pending) return `<b>${name}</b>${sub}<span style="color:${T.mute}">待核（缺依据）</span>`;
              const fullTxt = opts.formatValue ? opts.formatValue(d.value, raw) : fmtYuan(d.value);
              return `<b>${name}</b>${sub}<span style="color:${T.brand2};font-weight:700">${escHtml(fullTxt)}</span>`;
            },
          }),
          grid: { left: 12, right: 92, top: 12, bottom: 16, containLabel: true },
          xAxis: Object.assign({}, baseAxis(), {
            type: "value",
            axisLabel: {
              color: T.mute,
              fontSize: 10.5,
              formatter: (v) =>
                opts && opts.axisFormat
                  ? opts.axisFormat(v)
                  : opts && opts.formatValue
                    ? opts.formatValue(v, { rawValue: v, pending: false })
                    : fmtShortYuan(v),
            },
          }),
          yAxis: {
            type: "category",
            data: labels,
            axisLine: { onZero: false, lineStyle: { color: T.line } },
            axisTick: { show: false },
            axisLabel: {
              color: T.ink,
              fontSize: 11.5,
              width: 148,
              overflow: "truncate",
            },
          },
          series: [
            {
              type: "bar",
              data: seriesData,
              barMaxWidth: 18,
              emphasis: { focus: "self" },
            },
          ],
        },
        h,
      );
      return;
    }

    // SVG 降级路径（Node VM 单测兼容）
    const w = 640;
    const rowH = 28;
    const padL = 166;
    const padR = 90;
    const padT = 16;
    const h = Math.max(180, padT + rows.length * rowH + 16);
    const svg = mountSvg(container, w, h);
    const numericVals = rows
      .filter((r) => !r.pending && r.value != null && !Number.isNaN(Number(r.value)))
      .map((r) => Math.abs(Number(r.value)));
    const maxV = Math.max(1, ...numericVals);
    const barW = w - padL - padR;

    rows.forEach((r, idx) => {
      const y = padT + idx * rowH;
      const lbl = svgEl("text", { x: padL - 8, y: y + 17, "text-anchor": "end", "font-size": 12, fill: T.sub }, svg);
      lbl.textContent = String(r.label || "").slice(0, 18);
      const isPending = Boolean(r.pending) || r.value == null || Number.isNaN(Number(r.value));
      if (isPending) {
        const txt = svgEl("text", { x: padL + 4, y: y + 17, "font-size": 12, "font-style": "italic", fill: T.mute }, svg);
        txt.textContent = "待核";
        bindHover(txt, () => [tipB(r.label), tipBr(), tipText("待核（缺依据）")]);
        return;
      }
      const val = Number(r.value);
      const bw = Math.max(2, (Math.abs(val) / maxV) * barW);
      const color = val < 0 ? T.red : r.color || COLORS[0];
      const rect = svgEl("rect", { x: padL, y: y + 5, width: bw, height: 16, rx: 4, fill: color }, svg);
      const valText = opts.formatValue ? opts.formatValue(val, r) : fmtYuan(val);
      const txt = svgEl("text", { x: padL + bw + 6, y: y + 17, "font-size": 11.5, fill: T.ink }, svg);
      txt.textContent = valText;
      bindHover(rect, () => [tipB(r.label), tipBr(), tipText(valText)]);
    });
  }

  // ── 2. 双轴柱线组合图 ──
  function barLine(container, opts) {
    const T = getTheme();
    const rows = (opts && opts.rows) || [];
    if (!rows.length) return emptyState(container, opts && opts.emptyText);

    if (hasECharts()) {
      const labels = rows.map((r) => String(r.label || ""));
      const hasLine = rows.some((r) => r.lineValue != null && !Number.isNaN(Number(r.lineValue)));
      const barName = (opts && opts.barName) || "金额";
      const lineName = (opts && opts.lineName) || "趋势";
      const barData = rows.map((r) => {
        const bv = r.barValue == null || Number.isNaN(Number(r.barValue)) ? null : Number(r.barValue);
        if (bv == null) {
          return {
            value: null,
            _pending: true,
            _raw: r,
          };
        }
        return {
          value: bv,
          _pending: false,
          _raw: r,
          itemStyle: {
            color: linearGrad(0, 0, 0, 1, T.barTop, T.barBot),
            borderRadius: [5, 5, 0, 0],
          },
        };
      });
      const lineData = rows.map((r) =>
        r.lineValue == null || Number.isNaN(Number(r.lineValue)) ? null : Number(r.lineValue),
      );
      const rotateX = labels.length > 9 ? 28 : 0;

      const yAxes = [
        Object.assign({}, baseAxis(), {
          type: "value",
          axisLabel: {
            color: T.sub,
            fontSize: 11,
            formatter: (v) =>
              opts && opts.barShort
                ? opts.barShort(v)
                : opts && opts.formatBar && opts.formatBar !== fmtYuan
                  ? opts.formatBar(v)
                  : fmtShortYuan(v),
          },
        }),
      ];
      if (hasLine) {
        yAxes.push(
          Object.assign({}, baseAxis(), {
            type: "value",
            splitLine: { show: false },
            axisLabel: {
              color: T.sub,
              fontSize: 11,
              formatter: (v) => (opts && opts.lineUnit ? `${v}${opts.lineUnit}` : String(v)),
            },
          }),
        );
      }

      const series = [
        {
          name: barName,
          type: "bar",
          data: barData,
          barMaxWidth: 34,
          emphasis: {
            itemStyle: { color: T.brand },
          },
        },
      ];
      if (hasLine) {
        const lineColor = (opts && opts.lineColor) || T.org;
        const lineSeries = {
          name: lineName,
          type: "line",
          yAxisIndex: 1,
          data: lineData,
          smooth: 0.25,
          symbol: "circle",
          symbolSize: 7,
          lineStyle: { width: 2.5, color: lineColor },
          itemStyle: { color: lineColor, borderColor: T.surface, borderWidth: 1.5 },
          label:
            rows.length <= 14
              ? {
                  show: true,
                  position: "top",
                  fontSize: 10.5,
                  color: lineColor,
                  formatter: (p) =>
                    p.value == null ? "" : opts && opts.lineUnit ? `${p.value}${opts.lineUnit}` : String(p.value),
                }
              : { show: false },
        };
        if (opts && opts.markLineY != null) {
          const mlColor = (opts && opts.markLineColor) || T.mute;
          lineSeries.markLine = {
            silent: true,
            symbol: "none",
            lineStyle: { color: mlColor, type: "dashed", width: 1.2 },
            label: {
              position: "insideEndTop",
              distance: 4,
              formatter: opts.markLineLabel || `${opts.markLineY}${opts.lineUnit || ""}`,
              color: T.sub,
              backgroundColor: T.surface,
              padding: [1, 5],
              borderRadius: 3,
              fontSize: 10.5,
            },
            data: [{ yAxis: opts.markLineY }],
          };
        }
        series.push(lineSeries);
      }

      mountEChart(
        container,
        {
          tooltip: Object.assign(baseTooltip("axis"), {
            axisPointer: { type: "cross", lineStyle: { color: T.line } },
            formatter: (params) => {
              const list = Array.isArray(params) ? params : [params];
              if (!list.length) return "";
              const idx = list[0].dataIndex;
              const row = rows[idx] || {};
              const bv = row.barValue == null || Number.isNaN(Number(row.barValue)) ? null : Number(row.barValue);
              const lv = row.lineValue == null || Number.isNaN(Number(row.lineValue)) ? null : Number(row.lineValue);
              const bFmt = bv == null ? "待核" : opts && opts.formatBar ? opts.formatBar(bv) : fmtYuan(bv);
              let html = `<div style="font-weight:700;margin-bottom:2px">${escHtml(row.fullLabel || row.label)}</div>`;
              if (row.subtitle) {
                html += `<div style="color:${T.mute};font-size:11px;margin-bottom:4px">${escHtml(row.subtitle)}</div>`;
              }
              html += `<div><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${T.barTop};margin-right:6px"></span>${escHtml(barName)}：<b>${escHtml(bFmt)}</b></div>`;
              if (hasLine) {
                const lFmt = lv == null ? "待核" : opts && opts.lineUnit ? `${lv}${opts.lineUnit}` : String(lv);
                const safeLineCol = safeColor(opts && opts.lineColor, T.org);
                html += `<div><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${safeLineCol};margin-right:6px"></span>${escHtml(lineName)}：<b>${escHtml(lFmt)}</b></div>`;
              }
              return html;
            },
          }),
          legend: {
            top: 2,
            right: 12,
            itemWidth: 12,
            itemHeight: 8,
            textStyle: { fontSize: 11.5, color: T.sub },
          },
          grid: {
            left: 16,
            right: hasLine ? 20 : 16,
            top: 38,
            bottom: rotateX ? 28 : 16,
            containLabel: true,
          },
          xAxis: Object.assign({}, baseAxis(), {
            type: "category",
            data: labels,
            axisLabel: {
              color: T.sub,
              fontSize: 11,
              rotate: rotateX,
              interval: labels.length > 22 ? "auto" : 0,
              formatter: (v) => clipVisual(v, rotateX ? 86 : 96),
            },
          }),
          yAxis: yAxes,
          series,
        },
        (opts && opts.height) || 280,
      );
      return;
    }

    // SVG 降级路径
    const w = 720, h = 270;
    const padL = 62, padR = 54, padT = 24, padB = 40;
    const cw = w - padL - padR, ch = h - padT - padB;
    const svg = mountSvg(container, w, h);

    const bars = rows.map((r) => (r.barValue == null || Number.isNaN(Number(r.barValue)) ? null : Number(r.barValue)));
    const lines = rows.map((r) => (r.lineValue == null ? null : Number(r.lineValue)));
    const validBars = bars.filter((v) => v != null);
    const maxBar = Math.max(1, ...validBars);
    const validLines = lines.filter((v) => v != null);
    const maxLine = validLines.length ? Math.max(1, ...validLines) : 1;

    for (let i = 0; i <= 4; i++) {
      const y = padT + (ch * i) / 4;
      svgEl("line", { x1: padL, y1: y, x2: w - padR, y2: y, stroke: "#e2e8f0" }, svg);
      const t = svgEl("text", { x: padL - 6, y: y + 4, "text-anchor": "end", "font-size": 10.5, fill: "#64748b" }, svg);
      t.textContent = opts.barShort ? opts.barShort((maxBar * (4 - i)) / 4) : fmtShortYuan((maxBar * (4 - i)) / 4);
    }

    const step = cw / rows.length;
    const bw = Math.max(6, Math.min(34, step * 0.56));
    const pts = [];

    rows.forEach((r, i) => {
      const cx = padL + step * (i + 0.5);
      const bv = bars[i];
      let rect;
      if (bv == null) {
        const ph = Math.min(18, ch * 0.12);
        rect = svgEl("rect", {
          x: cx - bw / 2, y: padT + ch - ph, width: bw, height: ph, rx: 3, fill: "#f1f5f9", stroke: "#cbd5e1", "stroke-dasharray": "3,2",
        }, svg);
      } else {
        const bh = Math.max(0, (bv / maxBar) * ch);
        rect = svgEl("rect", {
          x: cx - bw / 2, y: padT + ch - bh, width: bw, height: bh, rx: 3, fill: "#2563eb", opacity: 0.85,
        }, svg);
      }
      if (i % Math.max(1, Math.ceil(rows.length / 10)) === 0 || rows.length <= 12) {
        const xl = svgEl("text", { x: cx, y: h - 14, "text-anchor": "middle", "font-size": 10.5, fill: "#64748b" }, svg);
        xl.textContent = String(r.label).slice(0, 10);
      }
      const lv = lines[i];
      if (lv != null) {
        const ly = padT + ch - (lv / maxLine) * ch;
        pts.push({ x: cx, y: ly, label: r.label, bv, lv });
      }
      const bFmt = bv == null ? "待核" : (opts.formatBar ? opts.formatBar(bv) : fmtYuan(bv));
      bindHover(rect, () => [
        tipB(r.label),
        tipBr(),
        tipText(`${opts.barName || "柱"}：${bFmt}`),
        lv != null ? [tipBr(), tipText(`${opts.lineName || "线"}：${lv}`)] : [],
      ]);
    });

    if (pts.length >= 2) {
      const d = pts.map((p, idx) => `${idx === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
      svgEl("path", { d, fill: "none", stroke: "#d97706", "stroke-width": 2.2 }, svg);
    }
    pts.forEach((p) => {
      const c = svgEl("circle", { cx: p.x, cy: p.y, r: 3.8, fill: "#d97706", stroke: "#fff", "stroke-width": 1.2 }, svg);
      bindHover(c, () => [tipB(p.label), tipBr(), tipText(`${opts.lineName || "线"}：${p.lv}`)]);
    });
  }

  // ── 3. 四象限气泡散点图（零误绿 + 相对画布气泡 + 聚焦主体 / 全量 / 秩分位切换） ──
  function rankPercentiles(vals) {
    const n = vals.length;
    if (n <= 1) return vals.map(() => 50);
    const indexed = vals.map((v, i) => ({ v, i })).sort((a, b) => a.v - b.v);
    const out = new Array(n);
    let k = 0;
    while (k < n) {
      let j = k;
      while (j + 1 < n && indexed[j + 1].v === indexed[k].v) j++;
      const avgRank = (k + j) / 2;
      const pct = Number(((avgRank / (n - 1)) * 100).toFixed(1));
      for (let m = k; m <= j; m++) out[indexed[m].i] = pct;
      k = j + 1;
    }
    return out;
  }

  function scatterQuadrant(container, opts) {
    const T = getTheme();
    const rawRows = (opts && opts.rows) || [];
    const rows = rawRows.filter(
      (r) => r.x != null && r.y != null && !Number.isNaN(Number(r.x)) && !Number.isNaN(Number(r.y)),
    );
    if (!rows.length) {
      return emptyState(container, (opts && opts.emptyText) || "缺少完整指标依据，象限待核");
    }

    const qLabels = (opts && opts.quadLabels) || ["明星核心", "高潜培育", "走量低效", "待核收缩"];
    const qColors = [T.grn, T.blue, T.org, T.red];
    const maxSize = Math.max(1, ...rows.map((r) => Math.max(0, Number(r.size || 0))));

    if (hasECharts()) {
      const xMed = opts && opts.xMedian != null && !Number.isNaN(Number(opts.xMedian)) ? Number(opts.xMedian) : null;
      const yMed = opts && opts.yMedian != null && !Number.isNaN(Number(opts.yMedian)) ? Number(opts.yMedian) : null;

      const xs = rows.map((r) => Number(r.x)).sort((a, b) => a - b);
      const ys = rows.map((r) => Number(r.y)).sort((a, b) => a - b);
      const pIdx = Math.max(0, Math.min(xs.length - 2, Math.floor(xs.length * 0.92)));
      const p92x = xs[pIdx] || 0;
      const p92y = ys[pIdx] || 0;
      const maxX = xs[xs.length - 1] || 0;
      const maxY = ys[ys.length - 1] || 0;
      const isSkewed =
        rows.length >= 10 &&
        ((p92x > 0 && maxX > p92x * 2.2) || (p92y > 0 && maxY > p92y * 2.2));
      const cleanBound = (v) => {
        if (v == null || !Number.isFinite(Number(v))) return null;
        const n = Number(v);
        if (Math.abs(n) >= 100) return Math.ceil(n);
        if (Math.abs(n) >= 10) return Math.ceil(n * 10) / 10;
        return Math.ceil(n * 100) / 100;
      };
      const fmtAxisNum = (v) => {
        const n = Number(v);
        if (!Number.isFinite(n)) return "";
        if (Math.abs(n) >= 1000) return n.toLocaleString("zh-CN", { maximumFractionDigits: 1 });
        return String(Number(n.toFixed(2)));
      };
      const focusMaxX =
        isSkewed && p92x > 0 && maxX > p92x * 2.2
          ? cleanBound(Math.max(p92x * 1.18, (xMed || 0) * 1.6))
          : null;
      const focusMaxY =
        isSkewed && p92y > 0 && maxY > p92y * 2.2
          ? cleanBound(Math.max(p92y * 1.18, (yMed || 0) * 1.6))
          : null;
      const outlierCount = isSkewed
        ? rows.filter(
            (r) =>
              (focusMaxX != null && Number(r.x) > focusMaxX) ||
              (focusMaxY != null && Number(r.y) > focusMaxY),
          ).length
        : 0;

      const rankX = rankPercentiles(rows.map((r) => Number(r.x)));
      const rankY = rankPercentiles(rows.map((r) => Number(r.y)));

      const shortFmt = (v, fmtFn) => {
        if (v == null || Number.isNaN(Number(v))) return "";
        if (fmtFn === fmtYuan) return fmtShortYuan(v);
        if (fmtFn) return String(fmtFn(v));
        return Number(v).toFixed(Math.abs(Number(v)) < 10 ? 1 : 0);
      };

      const buildOption = (mode) => {
        const isRank = mode === "rank";
        const byQuad = qLabels.map(() => []);
        const pendingPts = [];
        rows.forEach((r, idx) => {
          const pt = {
            value: [
              isRank ? rankX[idx] : Number(r.x),
              isRank ? rankY[idx] : Number(r.y),
              Math.max(0, Number(r.size || 0)),
            ],
            _raw: r,
            _rx: rankX[idx],
            _ry: rankY[idx],
          };
          const qi = qLabels.indexOf(r.quadrant);
          if (qi >= 0 && qi < 4) {
            byQuad[qi].push(pt);
          } else {
            pendingPts.push(pt);
          }
        });

        const markLines = [];
        const mxVal = isRank ? 50 : xMed;
        const myVal = isRank ? 50 : yMed;
        const pillStyle = {
          show: true,
          position: "insideEndTop",
          distance: 6,
          color: T.sub,
          backgroundColor: T.surface,
          borderColor: T.line,
          borderWidth: 1,
          borderRadius: 4,
          padding: [2, 6],
          fontSize: 10.5,
        };
        if (mxVal != null) {
          markLines.push({
            xAxis: mxVal,
            label: Object.assign({}, pillStyle, {
              formatter: isRank ? "X中位 50%" : `X中位 ${shortFmt(mxVal, opts && opts.formatX)}`,
            }),
          });
        }
        if (myVal != null) {
          markLines.push({
            yAxis: myVal,
            label: Object.assign({}, pillStyle, {
              formatter: isRank ? "Y中位 50%" : `Y中位 ${shortFmt(myVal, opts && opts.formatY)}`,
            }),
          });
        }

        const series = qLabels.map((ql, idx) => ({
          name: ql,
          type: "scatter",
          data: byQuad[idx],
          symbolSize: (val) => 7 + Math.sqrt(Math.max(0, Number(val[2] || 0)) / maxSize) * 11,
          itemStyle: {
            color: qColors[idx],
            opacity: 0.82,
            borderColor: T.surface,
            borderWidth: 1.2,
          },
          emphasis: { scale: 1.3 },
        }));
        if (pendingPts.length) {
          series.push({
            name: "待核 / 边界",
            type: "scatter",
            symbol: "diamond",
            data: pendingPts,
            symbolSize: (val) => 7 + Math.sqrt(Math.max(0, Number(val[2] || 0)) / maxSize) * 8,
            itemStyle: {
              color: T.mute,
              opacity: 0.78,
              borderColor: T.surface,
              borderWidth: 1.2,
            },
            emphasis: { scale: 1.25 },
          });
        }

        if (markLines.length && series.length) {
          const anchor = series.find((s) => s.data && s.data.length) || series[0];
          anchor.markLine = {
            silent: true,
            symbol: "none",
            lineStyle: { color: T.mute, type: "dashed", width: 1.2 },
            data: markLines,
          };
        }

        const dataZoom =
          mode === "focus" && isSkewed
            ? [
                {
                  type: "inside",
                  xAxisIndex: 0,
                  filterMode: "none",
                  startValue: Math.min(0, xs[0] || 0),
                  endValue: focusMaxX != null ? focusMaxX : undefined,
                },
                {
                  type: "inside",
                  yAxisIndex: 0,
                  filterMode: "none",
                  startValue: Math.min(0, ys[0] || 0),
                  endValue: focusMaxY != null ? focusMaxY : undefined,
                },
              ]
            : mode === "full" && isSkewed
              ? [
                  { type: "inside", xAxisIndex: 0, filterMode: "none" },
                  { type: "inside", yAxisIndex: 0, filterMode: "none" },
                ]
              : [];

        return {
          tooltip: Object.assign(baseTooltip("item"), {
            formatter: (p) => {
              const r = p.data && p.data._raw;
              if (!r) return "";
              const xv = opts && opts.formatX ? opts.formatX(r.x) : r.x;
              const yv = opts && opts.formatY ? opts.formatY(r.y) : r.y;
              const sub = r.subtitle
                ? `<div style="color:${T.mute};font-size:11px;margin-bottom:3px">${escHtml(r.subtitle)}</div>`
                : "";
              const rankLine = isRank
                ? `<div style="color:${T.sub};font-size:11px;margin-top:3px">排名分位：X ${escHtml(p.data._rx)}% · Y ${escHtml(p.data._ry)}%</div>`
                : "";
              return (
                `<div style="font-weight:700;margin-bottom:2px">${escHtml(r.fullLabel || r.label)} <span style="font-weight:500;color:${T.sub}">(${escHtml(r.quadrant || "待核")})</span></div>` +
                sub +
                `<div>${escHtml((opts && opts.xLabel) || "X")}：<b>${escHtml(xv)}</b></div>` +
                `<div>${escHtml((opts && opts.yLabel) || "Y")}：<b>${escHtml(yv)}</b></div>` +
                rankLine
              );
            },
          }),
          legend: {
            top: 2,
            left: "center",
            itemWidth: 10,
            itemHeight: 10,
            textStyle: { fontSize: 11.5, color: T.sub },
          },
          grid: { left: 22, right: 40, top: 56, bottom: 38, containLabel: true },
          dataZoom,
          xAxis: Object.assign({}, baseAxis(), {
            type: "value",
            min: isRank ? 0 : undefined,
            max: isRank ? 100 : undefined,
            name: isRank ? `${(opts && opts.xLabel) || "X"} · 排名分位(%)` : (opts && opts.xLabel) || "",
            nameLocation: "middle",
            nameGap: 26,
            nameTextStyle: { color: T.sub, fontSize: 11 },
            axisLabel: {
              color: T.sub,
              fontSize: 10.5,
              formatter: (v) =>
                isRank
                  ? `${fmtAxisNum(v)}%`
                  : opts && opts.formatX === fmtYuan
                    ? fmtShortYuan(v)
                    : fmtAxisNum(v),
            },
          }),
          yAxis: Object.assign({}, baseAxis(), {
            type: "value",
            min: isRank ? 0 : undefined,
            max: isRank ? 100 : undefined,
            name: isRank ? `${(opts && opts.yLabel) || "Y"} · 排名分位(%)` : (opts && opts.yLabel) || "",
            nameGap: 16,
            nameTextStyle: { color: T.sub, fontSize: 11, align: "left" },
            axisLabel: {
              color: T.sub,
              fontSize: 10.5,
              formatter: (v) =>
                isRank
                  ? `${fmtAxisNum(v)}%`
                  : opts && opts.formatY === fmtYuan
                    ? fmtShortYuan(v)
                    : fmtAxisNum(v),
            },
          }),
          series,
        };
      };

      const defaultMode = isSkewed ? "focus" : "full";
      const showBar = isSkewed || rows.length >= 8;
      if (showBar && typeof document !== "undefined" && typeof container.appendChild === "function") {
        disposeChart(container);
        setChildren(container);
        if (container.style) container.style.height = "auto";
        const bar = document.createElement("div");
        bar.className = "sc-bar";
        const modes = isSkewed
          ? [
              ["focus", "聚焦主体"],
              ["full", "全量视图"],
              ["rank", "排名分位(0~100)"],
            ]
          : [
              ["full", "数值视图"],
              ["rank", "排名分位(0~100)"],
            ];
        const seg = document.createElement("div");
        seg.className = "sc-seg";
        modes.forEach(([k, lbl]) => {
          const btn = document.createElement("button");
          btn.setAttribute("type", "button");
          btn.className = "sc-btn" + (k === defaultMode ? " on" : "");
          btn.setAttribute("data-sc-mode", k);
          btn.textContent = lbl;
          seg.appendChild(btn);
        });
        const hint = document.createElement("span");
        hint.className = "sc-hint";
        hint.textContent = isSkewed
          ? `含 ${outlierCount} 个超大户/极值点，已自动聚焦主体区（滚轮可缩放）`
          : "中位线按全量样本计算，可切换排名分位对比";
        setChildren(bar, seg, hint);
        const host = document.createElement("div");
        host.className = "sc-host";
        container.appendChild(bar);
        container.appendChild(host);
        container._ecHost = host;
        const chart = mountEChart(host, buildOption(defaultMode), (opts && opts.height) || 335);
        bar.querySelectorAll("button[data-sc-mode]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const m = btn.getAttribute("data-sc-mode");
            bar.querySelectorAll("button[data-sc-mode]").forEach((b) =>
              b.classList.toggle("on", b === btn),
            );
            chart.setOption(buildOption(m), true);
          });
        });
        return;
      }

      mountEChart(container, buildOption("full"), (opts && opts.height) || 335);
      return;
    }

    // SVG 降级路径
    const w = 660, h = 300;
    const padL = 62, padR = 24, padT = 24, padB = 38;
    const cw = w - padL - padR, ch = h - padT - padB;
    const svg = mountSvg(container, w, h);

    const maxX = Math.max(1, ...rows.map((r) => Number(r.x || 0))) * 1.1;
    const maxY = Math.max(1, ...rows.map((r) => Number(r.y || 0))) * 1.15;

    svgEl("rect", { x: padL, y: padT, width: cw, height: ch, fill: "#fafcff", stroke: "#cbd5e1" }, svg);
    if (opts.xMedian != null && !Number.isNaN(Number(opts.xMedian))) {
      const mx = padL + (Number(opts.xMedian) / maxX) * cw;
      svgEl("line", { x1: mx, y1: padT, x2: mx, y2: padT + ch, stroke: "#94a3b8", "stroke-dasharray": "4,4" }, svg);
    }
    if (opts.yMedian != null && !Number.isNaN(Number(opts.yMedian))) {
      const my = padT + ch - (Number(opts.yMedian) / maxY) * ch;
      svgEl("line", { x1: padL, y1: my, x2: padL + cw, y2: my, stroke: "#94a3b8", "stroke-dasharray": "4,4" }, svg);
    }

    const qlPos = [
      [padL + cw - 8, padT + 15, "end"],
      [padL + 8, padT + 15, "start"],
      [padL + cw - 8, padT + ch - 8, "end"],
      [padL + 8, padT + ch - 8, "start"],
    ];
    qLabels.forEach((ql, idx) => {
      const t = svgEl("text", { x: qlPos[idx][0], y: qlPos[idx][1], "text-anchor": qlPos[idx][2], "font-size": 11, fill: "#64748b", "font-weight": 600 }, svg);
      t.textContent = ql;
    });

    rows.forEach((r) => {
      const px = padL + (Number(r.x || 0) / maxX) * cw;
      const py = padT + ch - (Number(r.y || 0) / maxY) * ch;
      const rad = 4 + Math.sqrt(Math.max(0, Number(r.size || 0)) / maxSize) * 7;
      const qi = qLabels.indexOf(r.quadrant);
      const color = qi >= 0 && qi < 4 ? qColors[qi] : "#94a3b8";
      const c = svgEl("circle", { cx: px, cy: py, r: rad, fill: color, opacity: 0.78, stroke: "#fff", "stroke-width": 1.2 }, svg);
      const xvText = opts.formatX ? opts.formatX(r.x) : r.x;
      const yvText = opts.formatY ? opts.formatY(r.y) : r.y;
      bindHover(c, () => [
        tipB(r.fullLabel || r.label),
        tipText(`（${r.quadrant || "待核"}）`),
        tipBr(),
        tipText(`${opts.xLabel || "X"}：${xvText}`),
        tipBr(),
        tipText(`${opts.yLabel || "Y"}：${yvText}`),
      ]);
    });
    const xl = svgEl("text", { x: padL + cw / 2, y: h - 8, "text-anchor": "middle", "font-size": 11, fill: "#475569" }, svg);
    xl.textContent = opts.xLabel || "";
    const yl = svgEl("text", { x: 14, y: padT + ch / 2, "text-anchor": "middle", "font-size": 11, fill: "#475569", transform: `rotate(-90 14 ${padT + ch / 2})` }, svg);
    yl.textContent = opts.yLabel || "";
  }

  // ── 4. 帕累托 ABC 贡献图（优先中文品名 + 剔除全 0 柱） ──
  function pareto(container, opts) {
    const T = getTheme();
    const rawRows = (opts && opts.rows) || [];
    if (!rawRows.length) return emptyState(container, opts && opts.emptyText);
    const hasPos = rawRows.some((r) => r.net_sales_cents != null && Number(r.net_sales_cents) > 0);
    const filtered = hasPos
      ? rawRows.filter((r) => r.net_sales_cents == null || Number(r.net_sales_cents) > 0)
      : rawRows;
    const rows = filtered.length > 12 ? filtered.slice(0, 12) : filtered;
    barLine(container, {
      rows: rows.map((r) => {
        const cleanName = String(r.product_name || r.label || r.sku || "").trim();
        return {
          label: clipVisual(cleanName, 64),
          fullLabel: cleanName,
          subtitle: r.sku && String(r.sku) !== cleanName ? `商品条码：${r.sku}` : "",
          barValue: r.net_sales_cents,
          lineValue: r.cum_share_pct,
        };
      }),
      barName: "净销售额",
      lineName: "累计占比",
      lineUnit: "%",
      lineColor: T.sub,
      markLineY: 80,
      markLineLabel: "80% 核心线",
      formatBar: fmtYuan,
      height: (opts && opts.height) || 300,
    });
  }

  // ── 5. 三态热力图（升级版高质感原生 SVG：严格保留 data-cell="pending"/"value" 与 .svg-tip） ──
  function heatmap(container, opts) {
    const T = getTheme();
    const rows = (opts && opts.rows) || [];
    const cols = (opts && opts.cols) || [];
    if (!rows.length || !cols.length) return emptyState(container, opts && opts.emptyText);
    const showTotal = Boolean(opts && opts.showTotal);
    const showColTotals = Boolean(opts && opts.showColTotals);
    const availW = container && Number(container.clientWidth) ? Number(container.clientWidth) : 0;
    const rowH = availW > 0 && rows.length <= 8 ? 38 : 32;
    const maxRowW = Math.max(...rows.map((r) => visualWidth(r.name || "")));
    const padL = Math.max(124, Math.min(182, Math.ceil(maxRowW) + 20));
    const needRotate = cols.some((c) => visualWidth(c) > 46) || cols.length >= 9;
    const padT = needRotate ? 56 : 34;
    const totalColW = showTotal ? 88 : 0;
    const padR = needRotate ? (showTotal ? 16 : 32) : 14;
    const minCell = cols.length >= 10 ? 44 : 64;
    const maxCell = showTotal ? 150 : 128;
    let cellW;
    if (availW > 0) {
      const usableW = Math.max(availW - 6, 480) - padL - padR - totalColW;
      const fitCell = Math.floor(usableW / cols.length);
      cellW = Math.max(minCell, Math.min(maxCell, fitCell));
    } else {
      const targetW = 760;
      cellW = Math.max(64, Math.min(112, Math.floor((targetW - padL - padR - totalColW) / cols.length)));
    }
    const w = Math.max(420, padL + cols.length * cellW + totalColW + padR);
    const extraFootH = showColTotals ? rowH + 8 : 0;
    const h = padT + rows.length * rowH + extraFootH + 16;
    disposeChart(container);
    setChildren(container);
    if (container.style) {
      container.style.height = "";
      const customMaxH = opts && opts.maxHeight ? String(opts.maxHeight) : "";
      container.style.maxHeight = customMaxH || (rows.length > 14 ? "460px" : "");
      container.style.overflowY = customMaxH || rows.length > 14 ? "auto" : "";
    }
    const svg = svgEl(
      "svg",
      {
        viewBox: `0 0 ${w} ${h}`,
        width: w,
        height: h,
        style: `display:block;width:${w}px;height:${h}px;overflow:visible`,
      },
      container,
    );
    let maxV = 1;
    rows.forEach((r) =>
      (r.values_cents || []).forEach((v) => {
        if (v != null && !Number.isNaN(Number(v)) && Math.abs(Number(v)) > maxV) maxV = Math.abs(Number(v));
      }),
    );

    cols.forEach((c, j) => {
      const cx = padL + j * cellW + cellW / 2;
      const attrs = needRotate
        ? {
            x: cx - 6,
            y: padT - 10,
            "text-anchor": "start",
            "font-size": 11,
            "font-weight": 600,
            fill: T.sub,
            transform: `rotate(-28 ${cx - 6} ${padT - 10})`,
          }
        : {
            x: cx,
            y: 22,
            "text-anchor": "middle",
            "font-size": 11,
            "font-weight": 600,
            fill: T.sub,
          };
      const t = svgEl("text", attrs, svg);
      t.textContent = clipVisual(String(c), needRotate ? 72 : cellW - 4);
      bindHover(t, () => tipB(c));
    });

    if (showTotal) {
      const totX = padL + cols.length * cellW + totalColW / 2 + 4;
      const th = svgEl(
        "text",
        {
          x: totX,
          y: padT - (needRotate ? 12 : 12),
          "text-anchor": "middle",
          "font-size": 11,
          "font-weight": 700,
          fill: T.brand,
        },
        svg,
      );
      th.textContent = "期间合计";
    }

    rows.forEach((r, i) => {
      const y = padT + i * rowH;
      const rl = svgEl(
        "text",
        { x: padL - 10, y: y + 20, "text-anchor": "end", "font-size": 11.5, fill: T.ink },
        svg,
      );
      rl.textContent = clipVisual(String(r.name || ""), padL - 16);
      bindHover(rl, () => [
        tipB(r.name),
        r.sku && String(r.sku) !== String(r.name)
          ? [tipBr(), tipSpan(`商品条码：${r.sku}`, T.mute)]
          : [],
      ]);
      let rowSum = 0;
      let hasAnyVal = false;
      (r.values_cents || []).forEach((v, j) => {
        const isPending = v == null || Number.isNaN(Number(v));
        const x = padL + j * cellW + 2;
        const cw = cellW - 4;
        const ch = rowH - 5;
        if (isPending) {
          const rect = svgEl(
            "rect",
            {
              x,
              y: y + 2.5,
              width: cw,
              height: ch,
              rx: 5,
              fill: T.pendingBg,
              stroke: T.pendingStroke,
              "stroke-dasharray": "3,2",
            },
            svg,
          );
          const txt = svgEl(
            "text",
            {
              x: x + cw / 2,
              y: y + 20,
              "text-anchor": "middle",
              "font-size": 10.5,
              fill: T.mute,
              "data-cell": "pending",
            },
            svg,
          );
          txt.textContent = "待核";
          const tipFn = () => [
            tipB(`${r.name} · ${cols[j]}`),
            tipBr(),
            tipSpan("待核（缺依据）", T.mute),
          ];
          bindHover(rect, tipFn);
          bindHover(txt, tipFn);
          return;
        }
        const nv = Number(v);
        rowSum += nv;
        hasAnyVal = true;
        let fill = T.heatZeroBg;
        let stroke = T.heatZeroBorder;
        let textColor = T.heatZeroText;
        if (nv < 0) {
          fill = T.heatNegBg;
          stroke = T.heatNegBorder;
          textColor = T.red;
        } else if (nv > 0) {
          stroke = "none";
          const ratio = Math.min(1, nv / maxV);
          const idxR = ratio > 0.72 ? 3 : ratio > 0.45 ? 2 : ratio > 0.2 ? 1 : 0;
          fill = T.heatRamp[idxR].bg;
          textColor = T.heatRamp[idxR].fg;
        }
        const rect = svgEl(
          "rect",
          {
            x,
            y: y + 2.5,
            width: cw,
            height: ch,
            rx: 5,
            fill,
            stroke: stroke === "none" ? undefined : stroke,
          },
          svg,
        );
        const txt = svgEl(
          "text",
          {
            x: x + cw / 2,
            y: y + 20,
            "text-anchor": "middle",
            "font-size": cellW < 52 ? 9.5 : 10.5,
            "font-weight": nv > 0 ? 600 : 400,
            fill: textColor,
            "data-cell": "value",
          },
          svg,
        );
        txt.textContent = fmtShortYuan(nv);
        const tipFn = () => [
          tipB(`${r.name} · ${cols[j]}`),
          tipBr(),
          tipB(fmtYuan(nv), nv === 0 ? T.mute : T.brand2),
        ];
        bindHover(rect, tipFn);
        bindHover(txt, tipFn);
      });

      if (showTotal) {
        const totalVal = r.total_cents != null ? Number(r.total_cents) : hasAnyVal ? rowSum : null;
        const tx = padL + cols.length * cellW + 8;
        const tw = totalColW - 8;
        const thBox = rowH - 5;
        const tRect = svgEl(
          "rect",
          {
            x: tx,
            y: y + 2.5,
            width: tw,
            height: thBox,
            rx: 5,
            fill: T.heatTotBg,
            stroke: T.heatTotBorder,
          },
          svg,
        );
        const tTxt = svgEl(
          "text",
          {
            x: tx + tw / 2,
            y: y + 20,
            "text-anchor": "middle",
            "font-size": 10.5,
            "font-weight": 700,
            fill: T.brand,
          },
          svg,
        );
        tTxt.textContent = totalVal != null ? fmtWan(totalVal) : "待核";
        const totTip = () => [
          tipB(`${r.name} · 期间合计`),
          tipBr(),
          tipB(totalVal != null ? fmtYuan(totalVal) : "待核", T.brand2),
        ];
        bindHover(tRect, totTip);
        bindHover(tTxt, totTip);
      }
    });

    if (showColTotals) {
      const fy = padT + rows.length * rowH + 6;
      svgEl("line", { x1: padL, y1: fy - 3, x2: padL + cols.length * cellW + totalColW, y2: fy - 3, stroke: T.heatTotBorder, "stroke-dasharray": "3,2" }, svg);
      const fl = svgEl(
        "text",
        { x: padL - 10, y: fy + rowH / 2 + 4, "text-anchor": "end", "font-size": 11.5, "font-weight": 700, fill: T.brand },
        svg,
      );
      fl.textContent = "合计";
      let grandTot = 0;
      cols.forEach((c, j) => {
        let cSum = 0;
        let hasAny = false;
        rows.forEach((r) => {
          const v = (r.values_cents || [])[j];
          if (v != null && !Number.isNaN(Number(v))) {
            cSum += Number(v);
            hasAny = true;
          }
        });
        grandTot += cSum;
        const x = padL + j * cellW + 2;
        const cw = cellW - 4;
        const ch = rowH - 6;
        const rBox = svgEl("rect", { x, y: fy + 2, width: cw, height: ch, rx: 5, fill: T.heatTotBg, stroke: T.heatTotBorder }, svg);
        const rTxt = svgEl(
          "text",
          { x: x + cw / 2, y: fy + rowH / 2 + 4, "text-anchor": "middle", "font-size": 10.5, "font-weight": 700, fill: T.brand },
          svg,
        );
        rTxt.textContent = hasAny ? fmtWan(cSum) : "待核";
        const tipFn = () => [
          tipB(`${c} · 合计`),
          tipBr(),
          tipB(hasAny ? fmtYuan(cSum) : "待核", T.brand2),
        ];
        bindHover(rBox, tipFn);
        bindHover(rTxt, tipFn);
      });
      if (showTotal) {
        const tx = padL + cols.length * cellW + 8;
        const tw = totalColW - 8;
        const ch = rowH - 6;
        const gBox = svgEl("rect", { x: tx, y: fy + 2, width: tw, height: ch, rx: 5, fill: T.heatGrandBg }, svg);
        const gTxt = svgEl(
          "text",
          { x: tx + tw / 2, y: fy + rowH / 2 + 4, "text-anchor": "middle", "font-size": 10.5, "font-weight": 700, fill: "#ffffff" },
          svg,
        );
        gTxt.textContent = fmtWan(grandTot);
        const gTip = () => [tipB("全部合计"), tipBr(), tipB(fmtYuan(grandTot), T.brand2)];
        bindHover(gBox, gTip);
        bindHover(gTxt, gTip);
      }
    }
  }

  // ── 6. 现代环形结构图 ──
  function donut(container, opts) {
    const T = getTheme();
    const COLORS = getColors();
    const items = ((opts && opts.rows) || []).filter((x) => Number(x.value || 0) > 0);
    if (!items.length) return emptyState(container, opts && opts.emptyText);
    const total = items.reduce((a, b) => a + Number(b.value || 0), 0);

    if (hasECharts()) {
      const centerTitle = (opts && opts.centerTitle) || "合计";
      const centerVal =
        opts && opts.centerValue != null
          ? String(opts.centerValue)
          : opts && opts.formatValue === fmtYuan
            ? fmtWan(total)
            : String(Math.round(total));
      mountEChart(
        container,
        {
          tooltip: Object.assign(baseTooltip("item"), {
            formatter: (p) => {
              const vFmt = opts && opts.formatValue ? opts.formatValue(p.value) : p.value;
              return `<b>${escHtml(p.name)}</b><br>${escHtml(vFmt)}（<b>${escHtml(p.percent)}%</b>）`;
            },
          }),
          legend: {
            orient: "vertical",
            right: 8,
            top: "middle",
            itemWidth: 10,
            itemHeight: 10,
            icon: "circle",
            textStyle: { fontSize: 12, color: T.sub },
            formatter: (name) => {
              const safeName = sanitizeRichText(name);
              const hit = items.find((x) => String(x.label) === name);
              if (!hit) return safeName;
              const pct = ((Number(hit.value) / total) * 100).toFixed(1);
              return `${safeName.slice(0, 10)}  ${pct}%`;
            },
          },
          title: {
            text: centerVal,
            subtext: centerTitle,
            left: "33%",
            top: "40%",
            textAlign: "center",
            textStyle: { fontSize: 18, fontWeight: 800, color: T.ink },
            subtextStyle: { fontSize: 11, color: T.mute },
          },
          series: [
            {
              type: "pie",
              radius: ["64%", "80%"],
              center: ["34%", "50%"],
              avoidLabelOverlap: true,
              itemStyle: { borderRadius: 5, borderColor: T.surface, borderWidth: 2.5 },
              label: { show: false },
              emphasis: { scale: true, scaleSize: 6 },
              data: items.map((it, idx) => ({
                name: String(it.label),
                value: Number(it.value),
                itemStyle: { color: it.color || COLORS[idx % COLORS.length] },
              })),
            },
          ],
        },
        (opts && opts.height) || 280,
      );
      return;
    }

    // SVG 降级路径
    const w = 440, h = 230, cx = 115, cy = 115, rOut = 84, rIn = 46;
    const svg = mountSvg(container, w, h);
    let angle = -Math.PI / 2;

    items.forEach((it, idx) => {
      const val = Number(it.value || 0);
      const slice = (val / total) * Math.PI * 2;
      const x1 = cx + rOut * Math.cos(angle), y1 = cy + rOut * Math.sin(angle);
      const x2 = cx + rOut * Math.cos(angle + slice), y2 = cy + rOut * Math.sin(angle + slice);
      const x3 = cx + rIn * Math.cos(angle + slice), y3 = cy + rIn * Math.sin(angle + slice);
      const x4 = cx + rIn * Math.cos(angle), y4 = cy + rIn * Math.sin(angle);
      const large = slice > Math.PI ? 1 : 0;
      const d = `M${x1},${y1} A${rOut},${rOut} 0 ${large},1 ${x2},${y2} L${x3},${y3} A${rIn},${rIn} 0 ${large},0 ${x4},${y4} Z`;
      const color = it.color || COLORS[idx % COLORS.length];
      const path = svgEl("path", { d, fill: color, stroke: "#fff", "stroke-width": 1.5 }, svg);
      const vFmt = opts.formatValue ? opts.formatValue(val) : val;
      bindHover(path, () => [
        tipB(it.label),
        tipBr(),
        tipText(`${vFmt}（${((val / total) * 100).toFixed(1)}%）`),
      ]);
      angle += slice;

      const ly = 26 + idx * 22;
      svgEl("rect", { x: 230, y: ly - 9, width: 10, height: 10, rx: 2, fill: color }, svg);
      const lt = svgEl("text", { x: 246, y: ly, "font-size": 12, fill: "#334155" }, svg);
      lt.textContent = `${String(it.label).slice(0, 10)} (${((val / total) * 100).toFixed(1)}%)`;
    });
  }

  // ── 7. 浮动损益瀑布桥（custom 精确区间绘制，跨零线与负合计严格保真） ──
  function waterfall(container, opts) {
    const T = getTheme();
    const steps = (opts && opts.rows) || [];
    if (!steps.length) return emptyState(container, opts && opts.emptyText);

    if (hasECharts()) {
      let running = 0;
      const labels = steps.map((s) => String(s.displayLabel || s.label || ""));
      const meta = [];
      const customData = [];

      steps.forEach((s, idx) => {
        const disp = String(s.displayLabel || s.label || "");
        if (s.pending || s.value == null || Number.isNaN(Number(s.value))) {
          meta.push({ label: disp, pending: true, value: null, low: 0, high: 0, kind: 2 });
          customData.push({ value: [idx, 0, 0, 0, 2], _low: 0, _high: 0, _pending: true });
          return;
        }
        const val = Number(s.value || 0);
        if (s.total) {
          running = val;
          const low = Math.min(0, val);
          const high = Math.max(0, val);
          meta.push({ label: disp, pending: false, value: val, low, high, kind: 0 });
          customData.push({ value: [idx, low, high, val, 0], _low: low, _high: high, _pending: false });
          return;
        }
        const start = running;
        running += val;
        const low = Math.min(start, running);
        const high = Math.max(start, running);
        const kind = val === 0 ? 3 : val > 0 ? 1 : -1;
        meta.push({ label: disp, pending: false, value: val, low, high, kind });
        customData.push({ value: [idx, low, high, val, kind], _low: low, _high: high, _pending: false });
      });

      const numericVals = meta.filter((m) => !m.pending && m.value != null).map((m) => m.value);
      const allNonPositive = numericVals.length > 0 && numericVals.every((v) => v <= 0);

      mountEChart(
        container,
        {
          tooltip: Object.assign(baseTooltip("axis"), {
            axisPointer: { type: "shadow", shadowStyle: { color: T.shadowPointer } },
            formatter: (params) => {
              const list = Array.isArray(params) ? params : [params];
              const idx = list[0] ? list[0].dataIndex : 0;
              const m = meta[idx];
              if (!m) return "";
              if (m.pending) return `<b>${escHtml(m.label)}</b><br><span style="color:${T.mute}">待核（缺依据）</span>`;
              const col =
                m.kind === 3
                  ? T.mute
                  : m.value < 0
                    ? T.red
                    : m.kind === 0
                      ? T.brand2
                      : T.grn;
              return `<b>${escHtml(m.label)}</b><br><b style="color:${safeColor(col, T.brand2)}">${escHtml(fmtYuan(m.value))}</b>`;
            },
          }),
          grid: { left: 22, right: 20, top: 36, bottom: 38, containLabel: true },
          xAxis: Object.assign({}, baseAxis(), {
            type: "category",
            data: labels,
            axisLabel: {
              color: T.sub,
              fontSize: 11,
              interval: 0,
              rotate: labels.length > 5 ? 20 : 0,
            },
          }),
          yAxis: Object.assign({}, baseAxis(), {
            type: "value",
            axisLabel: { color: T.sub, fontSize: 11, formatter: (v) => fmtShortYuan(v) },
          }),
          series: [
            {
              name: "损益构成",
              type: "custom",
              encode: { x: 0, y: [1, 2] },
              data: customData,
              renderItem: (params, api) => {
                const idx = api.value(0);
                const low = api.value(1);
                const high = api.value(2);
                const val = api.value(3);
                const kind = api.value(4);
                const bw = Math.min(44, api.size([1, 0])[0] * 0.54);
                const zeroPt = api.coord([idx, 0]);
                const x = zeroPt[0] - bw / 2;

                if (kind === 2) {
                  const ph = 20;
                  const py = allNonPositive ? zeroPt[1] + 4 : zeroPt[1] - ph;
                  const txtY = allNonPositive ? py + ph + 4 : py - 6;
                  return {
                    type: "group",
                    children: [
                      {
                        type: "rect",
                        shape: { x, y: py, width: bw, height: ph, r: 4 },
                        style: {
                          fill: T.pendingBg,
                          stroke: T.pendingStroke,
                          lineWidth: 1.2,
                          lineDash: [4, 3],
                        },
                      },
                      {
                        type: "text",
                        style: {
                          x: zeroPt[0],
                          y: txtY,
                          text: "待核",
                          textAlign: "center",
                          textVerticalAlign: allNonPositive ? "top" : "bottom",
                          fill: T.mute,
                          font: "italic 11px sans-serif",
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
                          y: zPt[1] - 7,
                          text: "0",
                          textAlign: "center",
                          textVerticalAlign: "bottom",
                          fill: T.mute,
                          font: "500 11px sans-serif",
                        },
                      },
                    ],
                  };
                }

                const topPt = api.coord([idx, high]);
                const botPt = api.coord([idx, low]);
                const y = Math.min(topPt[1], botPt[1]);
                const h = Math.max(3, Math.abs(botPt[1] - topPt[1]));
                const fillColor =
                  kind === 0
                    ? val < 0
                      ? T.red
                      : linearGrad(0, 0, 0, 1, T.barTop, T.barBot)
                    : kind > 0
                      ? T.grn
                      : T.red;
                const txt = kind === 0 ? fmtShortYuan(val) : (val > 0 ? "+" : "") + fmtShortYuan(val);
                const isNeg = val < 0;
                const labelY = isNeg ? y + h + 6 : y - 6;
                return {
                  type: "group",
                  children: [
                    {
                      type: "rect",
                      shape: { x, y, width: bw, height: h, r: 4 },
                      style: { fill: fillColor },
                    },
                    {
                      type: "text",
                      style: {
                        x: zeroPt[0],
                        y: labelY,
                        text: txt,
                        textAlign: "center",
                        textVerticalAlign: isNeg ? "top" : "bottom",
                        fill: isNeg ? T.red : kind === 0 ? T.brand2 : T.grn,
                        font: "600 11px sans-serif",
                      },
                    },
                  ],
                };
              },
            },
          ],
        },
        (opts && opts.height) || 295,
      );
      return;
    }

    // SVG 降级路径
    const w = 680, h = 270, padL = 64, padR = 20, padT = 24, padB = 42;
    const cw = w - padL - padR, ch = h - padT - padB;
    const svg = mountSvg(container, w, h);
    let running = 0;
    const bars = steps.map((s) => {
      const disp = String(s.displayLabel || s.label || "");
      if (s.pending || s.value == null) return { ...s, label: disp, start: 0, end: 0, pending: true };
      const val = Number(s.value || 0);
      if (s.total) {
        running = val;
        return { ...s, label: disp, start: 0, end: val };
      }
      const start = running;
      running += val;
      return { ...s, label: disp, start, end: running };
    });
    const maxV = Math.max(1, ...bars.map((b) => Math.max(Math.abs(b.start), Math.abs(b.end))));
    const minV = Math.min(0, ...bars.map((b) => Math.min(b.start, b.end)));
    const span = Math.max(1, maxV - minV);
    const yOf = (v) => padT + ((maxV - v) / span) * ch;
    const stepW = cw / bars.length;
    const bw = Math.min(48, stepW * 0.6);

    bars.forEach((b, idx) => {
      const x = padL + stepW * (idx + 0.5) - bw / 2;
      const xl = svgEl("text", { x: x + bw / 2, y: h - 14, "text-anchor": "middle", "font-size": 11, fill: T.sub }, svg);
      xl.textContent = clipVisual(String(b.label), 72);
      if (b.pending) {
        const yMid = padT + ch * 0.55;
        const rect = svgEl("rect", { x, y: yMid, width: bw, height: Math.max(16, yOf(0) - yMid), rx: 3, fill: "none", stroke: T.mute, "stroke-dasharray": "4,3" }, svg);
        const pt = svgEl("text", { x: x + bw / 2, y: yMid - 6, "text-anchor": "middle", "font-size": 11, fill: T.mute }, svg);
        pt.textContent = "待核";
        bindHover(rect, () => [tipB(b.label), tipBr(), tipText("待核（缺依据）")]);
        return;
      }
      const y1 = yOf(Math.max(b.start, b.end));
      const y2 = yOf(Math.min(b.start, b.end));
      const nv = Number(b.value || 0);
      const color = b.total ? T.brand : nv === 0 ? T.mute : nv > 0 ? T.grn : T.red;
      const rect = svgEl("rect", { x, y: y1, width: bw, height: Math.max(2, y2 - y1), rx: 3, fill: color }, svg);
      bindHover(rect, () => [tipB(b.label), tipBr(), tipText(fmtYuan(b.value))]);
    });
  }

  // ── 8. 履约四段对照图 ──
  function funnelCompare(container, opts) {
    const T = getTheme();
    const items = (opts && opts.rows) || [];
    if (!items.length) return emptyState(container, opts && opts.emptyText);
    hbar(container, {
      rows: items.map((x) => ({
        label: x.label,
        value: x.value == null ? 0 : x.value,
        rawValue: x.value,
        pending: x.value == null || Boolean(x.pending),
        color: x.value == null ? T.mute : x.color || T.blue,
      })),
      formatValue: (v, r) => (r.pending || r.rawValue == null ? "待核" : String(v)),
      axisFormat: (v) => String(v),
    });
  }

  // ── 9. 半圆健康度仪表盘 ──
  function gauge(container, opts) {
    const T = getTheme();
    const rawVal = opts ? opts.value : null;
    const isPending = rawVal == null || Number.isNaN(Number(rawVal));

    if (hasECharts()) {
      const pct = isPending ? 0 : Math.max(0, Math.min(100, Number(rawVal)));
      const unit = (opts && opts.unit) != null ? opts.unit : "%";
      const label = (opts && opts.label) || (pct >= 80 ? "良好" : pct >= 60 ? "关注" : pct >= 40 ? "警戒" : "偏低");
      const valColor = isPending ? T.mute : pct >= 80 ? T.grn : pct >= 60 ? T.yel : pct >= 40 ? T.org : T.red;
      mountEChart(
        container,
        {
          series: [
            {
              type: "gauge",
              startAngle: 205,
              endAngle: -25,
              min: 0,
              max: 100,
              radius: "92%",
              center: ["50%", "58%"],
              axisLine: {
                lineStyle: {
                  width: 13,
                  color: [
                    [0.4, T.red],
                    [0.6, T.org],
                    [0.8, T.yel],
                    [1, T.grn],
                  ],
                },
              },
              pointer: {
                show: !isPending,
                width: 4.5,
                length: "54%",
                itemStyle: { color: T.brand2 },
              },
              axisTick: { show: false },
              splitLine: { length: 7, lineStyle: { color: T.surface, width: 2 } },
              axisLabel: { distance: -26, color: T.mute, fontSize: 10 },
              detail: {
                fontSize: 24,
                fontWeight: 800,
                offsetCenter: [0, "46%"],
                color: valColor,
                formatter: () =>
                  isPending
                    ? "待核"
                    : `${pct.toFixed(opts && opts.decimals != null ? opts.decimals : 1)}${sanitizeRichText(unit)}\n{s|${sanitizeRichText(label)}}`,
                rich: {
                  s: { fontSize: 12, color: T.sub, fontWeight: 500, padding: [4, 0, 0, 0] },
                },
              },
              data: [{ value: pct }],
            },
          ],
        },
        (opts && opts.height) || 220,
      );
      return;
    }

    // SVG 降级路径
    const w = 260, h = 150, cx = 130, cy = 120, rad = 84;
    const svg = mountSvg(container, w, h);
    svgEl("path", { d: `M${cx - rad},${cy} A${rad},${rad} 0 0,1 ${cx + rad},${cy}`, fill: "none", stroke: T.line, "stroke-width": 16, "stroke-linecap": "round" }, svg);
    if (isPending) {
      const t = svgEl("text", { x: cx, y: cy - 10, "text-anchor": "middle", "font-size": 20, "font-weight": 700, fill: T.mute }, svg);
      t.textContent = "待核";
      return;
    }
    const pct = Math.max(0, Math.min(100, Number(rawVal)));
    const endA = Math.PI - (pct / 100) * Math.PI;
    const ex = cx + rad * Math.cos(endA), ey = cy - rad * Math.sin(endA);
    svgEl("path", { d: `M${cx - rad},${cy} A${rad},${rad} 0 0,1 ${ex},${ey}`, fill: "none", stroke: pct >= 70 ? T.grn : pct >= 40 ? T.org : T.red, "stroke-width": 16, "stroke-linecap": "round" }, svg);
    const t = svgEl("text", { x: cx, y: cy - 10, "text-anchor": "middle", "font-size": 22, "font-weight": 700, fill: T.ink }, svg);
    t.textContent = pct.toFixed(1) + "%";
  }

  // ── 10. 资金 / 销售流向桑基图（仅 ECharts 模式，零外链） ──
  function sankey(container, opts) {
    const T = getTheme();
    const nodes = (opts && opts.nodes) || [];
    const links = ((opts && opts.links) || []).filter((l) => Number(l.value || 0) > 0);
    if (!nodes.length || !links.length) return emptyState(container, opts && opts.emptyText);
    if (!hasECharts()) return emptyState(container, "流向图需浏览器环境");

    const usedNames = new Set();
    links.forEach((l) => {
      usedNames.add(l.source);
      usedNames.add(l.target);
    });
    const activeNodes = nodes.filter((n) => usedNames.has(n.name));
    const nodeTotals = {};
    links.forEach((l) => {
      nodeTotals[l.target] = (nodeTotals[l.target] || 0) + Number(l.value);
    });
    if (opts && opts.rootName && opts.rootValue != null) {
      nodeTotals[opts.rootName] = Number(opts.rootValue);
    }

    const nodeColorMap = {
      "退前毛销售": T.brand,
      "期间净销售": T.blue,
      "已核销售成本": T.sky,
      "已核毛利一": T.grn,
      "销退冲减": T.red,
      "缺成本待核销售": T.mute,
    };
    const coloredNodes = activeNodes.map((n) =>
      nodeColorMap[n.name]
        ? Object.assign({}, n, { itemStyle: { color: nodeColorMap[n.name] } })
        : n,
    );

    mountEChart(
      container,
      {
        tooltip: Object.assign(baseTooltip("item"), {
          formatter: (p) => {
            if (p.dataType === "edge") {
              return `<b>${escHtml(p.data.source)} → ${escHtml(p.data.target)}</b><br><b style="color:${T.brand2}">${escHtml(fmtYuan(p.data.value))}</b>`;
            }
            const tv = nodeTotals[p.name];
            return `<b>${escHtml(p.name)}</b>` + (tv != null ? `<br><b style="color:${T.brand2}">${escHtml(fmtYuan(tv))}</b>` : "");
          },
        }),
        series: [
          {
            type: "sankey",
            animation: false,
            left: 10,
            right: 172,
            top: 14,
            bottom: 14,
            nodeGap: 14,
            nodeWidth: 16,
            nodeAlign: "justify",
            emphasis: { focus: "adjacency" },
            data: coloredNodes,
            links,
            lineStyle: { color: "gradient", curveness: 0.45, opacity: isDark() ? 0.44 : 0.36 },
            label: {
              color: T.ink,
              fontSize: 11.5,
              fontWeight: 600,
              formatter: (p) => {
                const tv = nodeTotals[p.name];
                const nm = clipVisual(p.name, 108);
                return tv != null ? `${nm} ${fmtWan(tv)}` : nm;
              },
            },
            levels: [
              { depth: 0, itemStyle: { color: T.brand } },
              { depth: 1, itemStyle: { color: T.blue } },
              { depth: 2, itemStyle: { color: T.grn } },
              { depth: 3, itemStyle: { color: T.org } },
            ],
          },
        ],
      },
      (opts && opts.height) || 300,
    );
  }

  // ── 11. 多维能力雷达图（仅 ECharts 模式） ──
  function radar(container, opts) {
    const T = getTheme();
    const indicators = (opts && opts.indicators) || [];
    const values = (opts && opts.values) || [];
    if (!indicators.length || !values.length) return emptyState(container, opts && opts.emptyText);
    if (!hasECharts()) return emptyState(container, "雷达图需浏览器环境");

    const seriesData = [
      {
        value: values,
        name: (opts && opts.name) || "当前表现",
        areaStyle: { color: isDark() ? "rgba(99, 102, 241, 0.28)" : "rgba(79, 70, 229, 0.18)" },
        lineStyle: { color: T.brand2, width: 2 },
        itemStyle: { color: T.brand2 },
        label: { show: true, fontSize: 10, color: T.ink },
      },
    ];
    if (opts && opts.reference != null) {
      seriesData.push({
        value: indicators.map(() => Number(opts.reference)),
        name: (opts && opts.referenceName) || "健康线",
        lineStyle: { color: T.grn, type: "dashed", width: 1.4 },
        itemStyle: { color: T.grn },
        symbol: "none",
      });
    }

    mountEChart(
      container,
      {
        tooltip: Object.assign(baseTooltip("item"), {
          formatter: (p) => {
            const vals = Array.isArray(p.value) ? p.value : [];
            const lines = indicators.map(
              (ind, i) => `${escHtml(ind.name)}：<b>${vals[i] != null ? escHtml(vals[i]) : "—"}</b>`,
            );
            return `<div style="font-weight:700;margin-bottom:4px">${escHtml(p.name)}</div>${lines.join("<br>")}`;
          },
        }),
        radar: {
          indicator: indicators,
          radius: "64%",
          center: ["50%", "54%"],
          axisName: { color: T.sub, fontSize: 11 },
          splitArea: { areaStyle: { color: T.radarArea } },
          splitLine: { lineStyle: { color: T.line } },
          axisLine: { lineStyle: { color: T.line } },
        },
        series: [{ type: "radar", data: seriesData }],
      },
      (opts && opts.height) || 235,
    );
  }

  global.SMBCharts = {
    escHtml,
    safeColor,
    sanitizeRichText,
    fmtYuan,
    fmtShortYuan,
    fmtWan,
    fmtCompactMoney,
    isDark,
    resizeAll,
    disposeAll,
    disposeInside,
    hbar,
    barLine,
    scatterQuadrant,
    pareto,
    heatmap,
    donut,
    waterfall,
    funnelCompare,
    gauge,
    sankey,
    radar,
  };
})(window);
