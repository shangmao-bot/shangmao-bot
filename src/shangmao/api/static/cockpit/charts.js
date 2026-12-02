/* 商贸Bot 经营驾驶舱离线可视化引擎（本地 ECharts 5 优先 + 原生 SVG 降级与三态热力图，零外链） */
(function (global) {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";
  const THEME = {
    brand: "#1e3a8a",
    brand2: "#3b5bdb",
    blue: "#2f6fde",
    sky: "#0ea5e9",
    grn: "#1f9d55",
    org: "#e8780c",
    yel: "#c99a06",
    red: "#d9363e",
    ink: "#1d2433",
    sub: "#5b6577",
    mute: "#8a93a3",
    line: "#e6e9f0",
    gridLine: "#f0f2f6",
  };
  const COLORS = [
    "#1e3a8a",
    "#3b82f6",
    "#14b8a6",
    "#f59e0b",
    "#8b5cf6",
    "#0ea5e9",
    "#ec4899",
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
    return fallback || THEME.brand;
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

  function mountEChart(container, option, minHeight) {
    disposeChart(container);
    container.innerHTML = "";
    if (minHeight && container.style) {
      container.style.height = typeof minHeight === "number" ? `${minHeight}px` : minHeight;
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
          animationDuration: 520,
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

  function showTip(evt, html) {
    const t = ensureTip();
    t.innerHTML = html;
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
    container.innerHTML = "";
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
    container.innerHTML = `<div class="ch-empty">${escHtml(msg || "暂无可展示数据")}</div>`;
  }

  function bindHover(el, htmlFn) {
    el.style.cursor = "pointer";
    el.addEventListener("mousemove", (e) => showTip(e, htmlFn()));
    el.addEventListener("mouseleave", hideTip);
  }

  function baseTooltip(trigger) {
    return {
      trigger: trigger || "axis",
      confine: true,
      backgroundColor: "#ffffff",
      borderColor: THEME.line,
      borderWidth: 1,
      padding: [8, 12],
      textStyle: { color: THEME.ink, fontSize: 12 },
      extraCssText: "box-shadow:0 8px 24px rgba(20,30,60,.12);border-radius:8px;",
    };
  }

  const baseAxis = {
    axisLine: { lineStyle: { color: THEME.line } },
    axisTick: { show: false },
    axisLabel: { color: THEME.sub, fontSize: 11 },
    splitLine: { lineStyle: { color: THEME.gridLine } },
  };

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
                  color: THEME.mute,
                  backgroundColor: "#f8fafc",
                  borderColor: "#cbd5e1",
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
            ? linearGrad(0, 0, 1, 0, "#fca5a5", THEME.red)
            : r.color
              ? r.color
              : linearGrad(0, 0, 1, 0, "#9bb3f7", THEME.brand);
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
            position: val < 0 ? "right" : "right",
            formatter: () => valText,
            color: val < 0 ? THEME.red : THEME.ink,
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
            axisPointer: { type: "shadow", shadowStyle: { color: "rgba(30,58,138,.05)" } },
            formatter: (params) => {
              const p = Array.isArray(params) ? params[0] : params;
              if (!p || !p.data) return "";
              const d = p.data;
              const raw = d._raw || {};
              const name = escHtml(raw.fullLabel || raw.label);
              const sub = raw.subtitle
                ? `<div style="color:#8a93a3;font-size:11px;margin-bottom:2px">${escHtml(raw.subtitle)}</div>`
                : "";
              if (d._pending) return `<b>${name}</b>${sub}<span style="color:#8a93a3">待核（缺依据）</span>`;
              const fullTxt = opts.formatValue ? opts.formatValue(d.value, raw) : fmtYuan(d.value);
              return `<b>${name}</b>${sub}<span style="color:#1e3a8a;font-weight:700">${escHtml(fullTxt)}</span>`;
            },
          }),
          grid: { left: 12, right: 92, top: 12, bottom: 16, containLabel: true },
          xAxis: Object.assign({}, baseAxis, {
            type: "value",
            axisLabel: {
              color: THEME.mute,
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
            axisLine: { onZero: false, lineStyle: { color: THEME.line } },
            axisTick: { show: false },
            axisLabel: {
              color: THEME.ink,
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
      const lbl = svgEl("text", { x: padL - 8, y: y + 17, "text-anchor": "end", "font-size": 12, fill: "#334155" }, svg);
      lbl.textContent = String(r.label || "").slice(0, 18);
      const isPending = Boolean(r.pending) || r.value == null || Number.isNaN(Number(r.value));
      if (isPending) {
        const txt = svgEl("text", { x: padL + 4, y: y + 17, "font-size": 12, "font-style": "italic", fill: "#64748b" }, svg);
        txt.textContent = "待核";
        bindHover(txt, () => `<b>${escHtml(r.label)}</b><br>待核（缺依据）`);
        return;
      }
      const val = Number(r.value);
      const bw = Math.max(2, (Math.abs(val) / maxV) * barW);
      const color = val < 0 ? THEME.red : r.color || COLORS[0];
      const rect = svgEl("rect", { x: padL, y: y + 5, width: bw, height: 16, rx: 4, fill: color }, svg);
      const valText = opts.formatValue ? opts.formatValue(val, r) : fmtYuan(val);
      const txt = svgEl("text", { x: padL + bw + 6, y: y + 17, "font-size": 11.5, fill: "#1e293b" }, svg);
      txt.textContent = valText;
      bindHover(rect, () => `<b>${escHtml(r.label)}</b><br>${escHtml(valText)}`);
    });
  }

  // ── 2. 双轴柱线组合图 ──
  function barLine(container, opts) {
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
            color: linearGrad(0, 0, 0, 1, "#3b5bdb", "#9bb3f7"),
            borderRadius: [5, 5, 0, 0],
          },
        };
      });
      const lineData = rows.map((r) =>
        r.lineValue == null || Number.isNaN(Number(r.lineValue)) ? null : Number(r.lineValue),
      );
      const rotateX = labels.length > 9 ? 28 : 0;

      const yAxes = [
        Object.assign({}, baseAxis, {
          type: "value",
          axisLabel: {
            color: THEME.sub,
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
          Object.assign({}, baseAxis, {
            type: "value",
            splitLine: { show: false },
            axisLabel: {
              color: THEME.sub,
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
            itemStyle: { color: THEME.brand },
          },
        },
      ];
      if (hasLine) {
        const lineColor = (opts && opts.lineColor) || THEME.org;
        const lineSeries = {
          name: lineName,
          type: "line",
          yAxisIndex: 1,
          data: lineData,
          smooth: 0.25,
          symbol: "circle",
          symbolSize: 7,
          lineStyle: { width: 2.5, color: lineColor },
          itemStyle: { color: lineColor, borderColor: "#fff", borderWidth: 1.5 },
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
          lineSeries.markLine = {
            silent: true,
            symbol: "none",
            lineStyle: { color: THEME.red, type: "dashed", width: 1.4 },
            label: {
              position: "insideEndTop",
              distance: 4,
              formatter: opts.markLineLabel || `${opts.markLineY}${opts.lineUnit || ""}`,
              color: THEME.red,
              backgroundColor: "rgba(255,255,255,0.9)",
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
            axisPointer: { type: "cross", lineStyle: { color: "#cbd5e1" } },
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
                html += `<div style="color:#8a93a3;font-size:11px;margin-bottom:4px">${escHtml(row.subtitle)}</div>`;
              }
              html += `<div><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#3b5bdb;margin-right:6px"></span>${escHtml(barName)}：<b>${escHtml(bFmt)}</b></div>`;
              if (hasLine) {
                const lFmt = lv == null ? "待核" : opts && opts.lineUnit ? `${lv}${opts.lineUnit}` : String(lv);
                const safeLineCol = safeColor(opts && opts.lineColor, THEME.org);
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
            textStyle: { fontSize: 11.5, color: THEME.sub },
          },
          grid: {
            left: 16,
            right: hasLine ? 20 : 16,
            top: 38,
            bottom: rotateX ? 28 : 16,
            containLabel: true,
          },
          xAxis: Object.assign({}, baseAxis, {
            type: "category",
            data: labels,
            axisLabel: {
              color: THEME.sub,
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
      bindHover(rect, () => `<b>${escHtml(r.label)}</b><br>${escHtml(opts.barName || "柱")}：${escHtml(bFmt)}` + (lv != null ? `<br>${escHtml(opts.lineName || "线")}：${escHtml(lv)}` : ""));
    });

    if (pts.length >= 2) {
      const d = pts.map((p, idx) => `${idx === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
      svgEl("path", { d, fill: "none", stroke: "#d97706", "stroke-width": 2.2 }, svg);
    }
    pts.forEach((p) => {
      const c = svgEl("circle", { cx: p.x, cy: p.y, r: 3.8, fill: "#d97706", stroke: "#fff", "stroke-width": 1.2 }, svg);
      bindHover(c, () => `<b>${escHtml(p.label)}</b><br>${escHtml(opts.lineName || "线")}：${escHtml(p.lv)}`);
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
    const rawRows = (opts && opts.rows) || [];
    const rows = rawRows.filter(
      (r) => r.x != null && r.y != null && !Number.isNaN(Number(r.x)) && !Number.isNaN(Number(r.y)),
    );
    if (!rows.length) {
      return emptyState(container, (opts && opts.emptyText) || "缺少完整指标依据，象限待核");
    }

    const qLabels = (opts && opts.quadLabels) || ["明星核心", "高潜培育", "走量低效", "待核收缩"];
    const qColors = [THEME.grn, THEME.blue, THEME.org, THEME.red];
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
          color: "#475569",
          backgroundColor: "rgba(255,255,255,0.92)",
          borderColor: "#cbd5e1",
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
            opacity: 0.78,
            borderColor: "#ffffff",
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
              color: "#94a3b8",
              opacity: 0.75,
              borderColor: "#ffffff",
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
            lineStyle: { color: "#94a3b8", type: "dashed", width: 1.2 },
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
                ? `<div style="color:#8a93a3;font-size:11px;margin-bottom:3px">${escHtml(r.subtitle)}</div>`
                : "";
              const rankLine = isRank
                ? `<div style="color:#64748b;font-size:11px;margin-top:3px">排名分位：X ${escHtml(p.data._rx)}% · Y ${escHtml(p.data._ry)}%</div>`
                : "";
              return (
                `<div style="font-weight:700;margin-bottom:2px">${escHtml(r.fullLabel || r.label)} <span style="font-weight:500;color:#5b6577">(${escHtml(r.quadrant || "待核")})</span></div>` +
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
            textStyle: { fontSize: 11.5, color: THEME.sub },
          },
          grid: { left: 22, right: 40, top: 56, bottom: 38, containLabel: true },
          dataZoom,
          xAxis: Object.assign({}, baseAxis, {
            type: "value",
            min: isRank ? 0 : undefined,
            max: isRank ? 100 : undefined,
            name: isRank ? `${(opts && opts.xLabel) || "X"} · 排名分位(%)` : (opts && opts.xLabel) || "",
            nameLocation: "middle",
            nameGap: 26,
            nameTextStyle: { color: THEME.sub, fontSize: 11 },
            axisLabel: {
              color: THEME.sub,
              fontSize: 10.5,
              formatter: (v) =>
                isRank
                  ? `${fmtAxisNum(v)}%`
                  : opts && opts.formatX === fmtYuan
                    ? fmtShortYuan(v)
                    : fmtAxisNum(v),
            },
          }),
          yAxis: Object.assign({}, baseAxis, {
            type: "value",
            min: isRank ? 0 : undefined,
            max: isRank ? 100 : undefined,
            name: isRank ? `${(opts && opts.yLabel) || "Y"} · 排名分位(%)` : (opts && opts.yLabel) || "",
            nameGap: 16,
            nameTextStyle: { color: THEME.sub, fontSize: 11, align: "left" },
            axisLabel: {
              color: THEME.sub,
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
        container.innerHTML = "";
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
        bar.innerHTML =
          `<div class="sc-seg">` +
          modes
            .map(
              ([k, lbl]) =>
                `<button type="button" class="sc-btn${k === defaultMode ? " on" : ""}" data-sc-mode="${k}">${lbl}</button>`,
            )
            .join("") +
          `</div>` +
          (isSkewed
            ? `<span class="sc-hint">含 ${outlierCount} 个超大户/极值点，已自动聚焦主体区（滚轮可缩放）</span>`
            : `<span class="sc-hint">中位线按全量样本计算，可切换排名分位对比</span>`);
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
      bindHover(c, () => `<b>${escHtml(r.fullLabel || r.label)}</b>（${escHtml(r.quadrant || "待核")}）<br>${escHtml(opts.xLabel || "X")}：${escHtml(xvText)}<br>${escHtml(opts.yLabel || "Y")}：${escHtml(yvText)}`);
    });
    const xl = svgEl("text", { x: padL + cw / 2, y: h - 8, "text-anchor": "middle", "font-size": 11, fill: "#475569" }, svg);
    xl.textContent = opts.xLabel || "";
    const yl = svgEl("text", { x: 14, y: padT + ch / 2, "text-anchor": "middle", "font-size": 11, fill: "#475569", transform: `rotate(-90 14 ${padT + ch / 2})` }, svg);
    yl.textContent = opts.yLabel || "";
  }

  // ── 4. 帕累托 ABC 贡献图（优先中文品名 + 剔除全 0 柱） ──
  function pareto(container, opts) {
    const rawRows = (opts && opts.rows) || [];
    if (!rawRows.length) return emptyState(container, opts && opts.emptyText);
    const hasPos = rawRows.some((r) => r.net_sales_cents != null && Number(r.net_sales_cents) > 0);
    const rows = hasPos
      ? rawRows.filter((r) => r.net_sales_cents == null || Number(r.net_sales_cents) > 0)
      : rawRows;
    barLine(container, {
      rows: rows.map((r) => {
        const cleanName = String(r.product_name || r.label || r.sku || "").trim();
        return {
          label: clipVisual(cleanName, 74),
          fullLabel: cleanName,
          subtitle: r.sku && String(r.sku) !== cleanName ? `商品条码：${r.sku}` : "",
          barValue: r.net_sales_cents,
          lineValue: r.cum_share_pct,
        };
      }),
      barName: "净销售额",
      lineName: "累计占比",
      lineUnit: "%",
      lineColor: THEME.red,
      markLineY: 80,
      markLineLabel: "80% 核心线",
      formatBar: fmtYuan,
      height: (opts && opts.height) || 300,
    });
  }

  // ── 5. 三态热力图（升级版高质感原生 SVG：严格保留 data-cell="pending"/"value" 与 .svg-tip） ──
  function heatmap(container, opts) {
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
    container.innerHTML = "";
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
            fill: THEME.sub,
            transform: `rotate(-28 ${cx - 6} ${padT - 10})`,
          }
        : {
            x: cx,
            y: 22,
            "text-anchor": "middle",
            "font-size": 11,
            "font-weight": 600,
            fill: THEME.sub,
          };
      const t = svgEl("text", attrs, svg);
      t.textContent = clipVisual(String(c), needRotate ? 72 : cellW - 4);
      bindHover(t, () => `<b>${escHtml(c)}</b>`);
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
          fill: THEME.brand,
        },
        svg,
      );
      th.textContent = "期间合计";
    }

    rows.forEach((r, i) => {
      const y = padT + i * rowH;
      const rl = svgEl(
        "text",
        { x: padL - 10, y: y + 20, "text-anchor": "end", "font-size": 11.5, fill: THEME.ink },
        svg,
      );
      rl.textContent = clipVisual(String(r.name || ""), padL - 16);
      bindHover(
        rl,
        () =>
          `<b>${escHtml(r.name)}</b>` +
          (r.sku && String(r.sku) !== String(r.name)
            ? `<br><span style="color:#64748b">商品条码：${escHtml(r.sku)}</span>`
            : ""),
      );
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
              fill: "#f8fafc",
              stroke: "#cbd5e1",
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
              fill: THEME.mute,
              "data-cell": "pending",
            },
            svg,
          );
          txt.textContent = "待核";
          const tipFn = () => `<b>${escHtml(r.name)} · ${escHtml(cols[j])}</b><br><span style="color:#8a93a3">待核（缺依据）</span>`;
          bindHover(rect, tipFn);
          bindHover(txt, tipFn);
          return;
        }
        const nv = Number(v);
        rowSum += nv;
        hasAnyVal = true;
        let fill = "#f8fafc";
        let stroke = "#edf2f7";
        let textColor = "#94a3b8";
        if (nv < 0) {
          fill = "#fdeeee";
          stroke = "#fecaca";
          textColor = THEME.red;
        } else if (nv > 0) {
          stroke = "none";
          const ratio = Math.min(1, nv / maxV);
          if (ratio > 0.72) {
            fill = "#1e3a8a";
            textColor = "#ffffff";
          } else if (ratio > 0.45) {
            fill = "#3b5bdb";
            textColor = "#ffffff";
          } else if (ratio > 0.2) {
            fill = "#9bb3f7";
            textColor = "#132a6b";
          } else {
            fill = "#e3ecff";
            textColor = "#1e3a8a";
          }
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
        const tipFn = () =>
          `<b>${escHtml(r.name)} · ${escHtml(cols[j])}</b><br><b style="color:${nv === 0 ? "#64748b" : "#1e3a8a"}">${escHtml(fmtYuan(nv))}</b>`;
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
            fill: "#f1f5fb",
            stroke: "#dbe4f8",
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
            fill: THEME.brand,
          },
          svg,
        );
        tTxt.textContent = totalVal != null ? fmtWan(totalVal) : "待核";
        const totTip = () =>
          `<b>${escHtml(r.name)} · 期间合计</b><br><b style="color:#1e3a8a">${escHtml(totalVal != null ? fmtYuan(totalVal) : "待核")}</b>`;
        bindHover(tRect, totTip);
        bindHover(tTxt, totTip);
      }
    });

    if (showColTotals) {
      const fy = padT + rows.length * rowH + 6;
      svgEl("line", { x1: padL, y1: fy - 3, x2: padL + cols.length * cellW + totalColW, y2: fy - 3, stroke: "#dbe4f8", "stroke-dasharray": "3,2" }, svg);
      const fl = svgEl(
        "text",
        { x: padL - 10, y: fy + rowH / 2 + 4, "text-anchor": "end", "font-size": 11.5, "font-weight": 700, fill: THEME.brand },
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
        const rBox = svgEl("rect", { x, y: fy + 2, width: cw, height: ch, rx: 5, fill: "#f1f5fb", stroke: "#dbe4f8" }, svg);
        const rTxt = svgEl(
          "text",
          { x: x + cw / 2, y: fy + rowH / 2 + 4, "text-anchor": "middle", "font-size": 10.5, "font-weight": 700, fill: THEME.brand },
          svg,
        );
        rTxt.textContent = hasAny ? fmtWan(cSum) : "待核";
        const tipFn = () => `<b>${escHtml(c)} · 合计</b><br><b style="color:#1e3a8a">${escHtml(hasAny ? fmtYuan(cSum) : "待核")}</b>`;
        bindHover(rBox, tipFn);
        bindHover(rTxt, tipFn);
      });
      if (showTotal) {
        const tx = padL + cols.length * cellW + 8;
        const tw = totalColW - 8;
        const ch = rowH - 6;
        const gBox = svgEl("rect", { x: tx, y: fy + 2, width: tw, height: ch, rx: 5, fill: "#1e3a8a" }, svg);
        const gTxt = svgEl(
          "text",
          { x: tx + tw / 2, y: fy + rowH / 2 + 4, "text-anchor": "middle", "font-size": 10.5, "font-weight": 700, fill: "#ffffff" },
          svg,
        );
        gTxt.textContent = fmtWan(grandTot);
        const gTip = () => `<b>全部合计</b><br><b style="color:#1e3a8a">${escHtml(fmtYuan(grandTot))}</b>`;
        bindHover(gBox, gTip);
        bindHover(gTxt, gTip);
      }
    }
  }

  // ── 6. 现代环形结构图 ──
  function donut(container, opts) {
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
            textStyle: { fontSize: 12, color: THEME.sub },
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
            textStyle: { fontSize: 18, fontWeight: 800, color: THEME.ink },
            subtextStyle: { fontSize: 11, color: THEME.mute },
          },
          series: [
            {
              type: "pie",
              radius: ["54%", "78%"],
              center: ["34%", "50%"],
              avoidLabelOverlap: true,
              itemStyle: { borderRadius: 6, borderColor: "#ffffff", borderWidth: 2 },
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
      bindHover(path, () => `<b>${escHtml(it.label)}</b><br>${escHtml(vFmt)}（${((val / total) * 100).toFixed(1)}%）`);
      angle += slice;

      const ly = 26 + idx * 22;
      svgEl("rect", { x: 230, y: ly - 9, width: 10, height: 10, rx: 2, fill: color }, svg);
      const lt = svgEl("text", { x: 246, y: ly, "font-size": 12, fill: "#334155" }, svg);
      lt.textContent = `${String(it.label).slice(0, 10)} (${((val / total) * 100).toFixed(1)}%)`;
    });
  }

  // ── 7. 浮动损益瀑布桥（custom 精确区间绘制，跨零线与负合计严格保真） ──
  function waterfall(container, opts) {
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
            axisPointer: { type: "shadow", shadowStyle: { color: "rgba(30,58,138,.05)" } },
            formatter: (params) => {
              const list = Array.isArray(params) ? params : [params];
              const idx = list[0] ? list[0].dataIndex : 0;
              const m = meta[idx];
              if (!m) return "";
              if (m.pending) return `<b>${escHtml(m.label)}</b><br><span style="color:#8a93a3">待核（缺依据）</span>`;
              const col =
                m.kind === 3
                  ? THEME.mute
                  : m.value < 0
                    ? THEME.red
                    : m.kind === 0
                      ? THEME.brand
                      : THEME.grn;
              return `<b>${escHtml(m.label)}</b><br><b style="color:${safeColor(col, THEME.brand)}">${escHtml(fmtYuan(m.value))}</b>`;
            },
          }),
          grid: { left: 22, right: 20, top: 36, bottom: 38, containLabel: true },
          xAxis: Object.assign({}, baseAxis, {
            type: "category",
            data: labels,
            axisLabel: {
              color: THEME.sub,
              fontSize: 11,
              interval: 0,
              rotate: labels.length > 5 ? 20 : 0,
            },
          }),
          yAxis: Object.assign({}, baseAxis, {
            type: "value",
            axisLabel: { color: THEME.sub, fontSize: 11, formatter: (v) => fmtShortYuan(v) },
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
                          fill: "#f8fafc",
                          stroke: "#94a3b8",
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
                          fill: THEME.mute,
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
                          fill: THEME.mute,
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
                      ? THEME.red
                      : linearGrad(0, 0, 0, 1, THEME.brand, "#3b5bdb")
                    : kind > 0
                      ? THEME.grn
                      : THEME.red;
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
                        fill: isNeg ? THEME.red : kind === 0 ? THEME.brand : THEME.grn,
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
      const xl = svgEl("text", { x: x + bw / 2, y: h - 14, "text-anchor": "middle", "font-size": 11, fill: "#475569" }, svg);
      xl.textContent = clipVisual(String(b.label), 72);
      if (b.pending) {
        const yMid = padT + ch * 0.55;
        const rect = svgEl("rect", { x, y: yMid, width: bw, height: Math.max(16, yOf(0) - yMid), rx: 3, fill: "none", stroke: "#94a3b8", "stroke-dasharray": "4,3" }, svg);
        const pt = svgEl("text", { x: x + bw / 2, y: yMid - 6, "text-anchor": "middle", "font-size": 11, fill: "#64748b" }, svg);
        pt.textContent = "待核";
        bindHover(rect, () => `<b>${escHtml(b.label)}</b><br>待核（缺依据）`);
        return;
      }
      const y1 = yOf(Math.max(b.start, b.end));
      const y2 = yOf(Math.min(b.start, b.end));
      const nv = Number(b.value || 0);
      const color = b.total ? THEME.brand : nv === 0 ? "#94a3b8" : nv > 0 ? THEME.grn : THEME.red;
      const rect = svgEl("rect", { x, y: y1, width: bw, height: Math.max(2, y2 - y1), rx: 3, fill: color }, svg);
      bindHover(rect, () => `<b>${escHtml(b.label)}</b><br>${escHtml(fmtYuan(b.value))}`);
    });
  }

  // ── 8. 履约四段对照图 ──
  function funnelCompare(container, opts) {
    const items = (opts && opts.rows) || [];
    if (!items.length) return emptyState(container, opts && opts.emptyText);
    hbar(container, {
      rows: items.map((x) => ({
        label: x.label,
        value: x.value == null ? 0 : x.value,
        rawValue: x.value,
        pending: x.value == null || Boolean(x.pending),
        color: x.value == null ? "#94a3b8" : x.color || THEME.blue,
      })),
      formatValue: (v, r) => (r.pending || r.rawValue == null ? "待核" : String(v)),
      axisFormat: (v) => String(v),
    });
  }

  // ── 9. 半圆健康度仪表盘 ──
  function gauge(container, opts) {
    const rawVal = opts ? opts.value : null;
    const isPending = rawVal == null || Number.isNaN(Number(rawVal));

    if (hasECharts()) {
      const pct = isPending ? 0 : Math.max(0, Math.min(100, Number(rawVal)));
      const unit = (opts && opts.unit) != null ? opts.unit : "%";
      const label = (opts && opts.label) || (pct >= 80 ? "良好" : pct >= 60 ? "关注" : pct >= 40 ? "警戒" : "偏低");
      const valColor = isPending ? THEME.mute : pct >= 80 ? THEME.grn : pct >= 60 ? THEME.yel : pct >= 40 ? THEME.org : THEME.red;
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
                    [0.4, THEME.red],
                    [0.6, THEME.org],
                    [0.8, THEME.yel],
                    [1, THEME.grn],
                  ],
                },
              },
              pointer: {
                show: !isPending,
                width: 4.5,
                length: "54%",
                itemStyle: { color: THEME.brand },
              },
              axisTick: { show: false },
              splitLine: { length: 7, lineStyle: { color: "#fff", width: 2 } },
              axisLabel: { distance: -26, color: THEME.mute, fontSize: 10 },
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
                  s: { fontSize: 12, color: THEME.sub, fontWeight: 500, padding: [4, 0, 0, 0] },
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
    svgEl("path", { d: `M${cx - rad},${cy} A${rad},${rad} 0 0,1 ${cx + rad},${cy}`, fill: "none", stroke: "#e2e8f0", "stroke-width": 16, "stroke-linecap": "round" }, svg);
    if (isPending) {
      const t = svgEl("text", { x: cx, y: cy - 10, "text-anchor": "middle", "font-size": 20, "font-weight": 700, fill: "#64748b" }, svg);
      t.textContent = "待核";
      return;
    }
    const pct = Math.max(0, Math.min(100, Number(rawVal)));
    const endA = Math.PI - (pct / 100) * Math.PI;
    const ex = cx + rad * Math.cos(endA), ey = cy - rad * Math.sin(endA);
    svgEl("path", { d: `M${cx - rad},${cy} A${rad},${rad} 0 0,1 ${ex},${ey}`, fill: "none", stroke: pct >= 70 ? THEME.grn : pct >= 40 ? THEME.org : THEME.red, "stroke-width": 16, "stroke-linecap": "round" }, svg);
    const t = svgEl("text", { x: cx, y: cy - 10, "text-anchor": "middle", "font-size": 22, "font-weight": 700, fill: "#1e293b" }, svg);
    t.textContent = pct.toFixed(1) + "%";
  }

  // ── 10. 资金 / 销售流向桑基图（仅 ECharts 模式，零外链） ──
  function sankey(container, opts) {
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
      "退前毛销售": THEME.brand,
      "期间净销售": THEME.blue,
      "已核销售成本": "#3b82f6",
      "已核毛利一": THEME.grn,
      "销退冲减": THEME.red,
      "缺成本待核销售": "#94a3b8",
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
              return `<b>${escHtml(p.data.source)} → ${escHtml(p.data.target)}</b><br><b style="color:#1e3a8a">${escHtml(fmtYuan(p.data.value))}</b>`;
            }
            const tv = nodeTotals[p.name];
            return `<b>${escHtml(p.name)}</b>` + (tv != null ? `<br><b style="color:#1e3a8a">${escHtml(fmtYuan(tv))}</b>` : "");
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
            lineStyle: { color: "gradient", curveness: 0.45, opacity: 0.36 },
            label: {
              color: THEME.ink,
              fontSize: 11.5,
              fontWeight: 600,
              formatter: (p) => {
                const tv = nodeTotals[p.name];
                const nm = clipVisual(p.name, 108);
                return tv != null ? `${nm} ${fmtWan(tv)}` : nm;
              },
            },
            levels: [
              { depth: 0, itemStyle: { color: THEME.brand } },
              { depth: 1, itemStyle: { color: THEME.blue } },
              { depth: 2, itemStyle: { color: THEME.grn } },
              { depth: 3, itemStyle: { color: THEME.org } },
            ],
          },
        ],
      },
      (opts && opts.height) || 300,
    );
  }

  // ── 11. 多维能力雷达图（仅 ECharts 模式） ──
  function radar(container, opts) {
    const indicators = (opts && opts.indicators) || [];
    const values = (opts && opts.values) || [];
    if (!indicators.length || !values.length) return emptyState(container, opts && opts.emptyText);
    if (!hasECharts()) return emptyState(container, "雷达图需浏览器环境");

    const seriesData = [
      {
        value: values,
        name: (opts && opts.name) || "当前表现",
        areaStyle: { color: "rgba(59, 91, 219, 0.22)" },
        lineStyle: { color: THEME.brand2, width: 2 },
        itemStyle: { color: THEME.brand2 },
        label: { show: true, fontSize: 10, color: THEME.ink },
      },
    ];
    if (opts && opts.reference != null) {
      seriesData.push({
        value: indicators.map(() => Number(opts.reference)),
        name: (opts && opts.referenceName) || "健康线",
        lineStyle: { color: THEME.grn, type: "dashed", width: 1.4 },
        itemStyle: { color: THEME.grn },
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
          axisName: { color: THEME.sub, fontSize: 11 },
          splitArea: { areaStyle: { color: ["#fbfcfe", "#f4f6fb"] } },
          splitLine: { lineStyle: { color: THEME.line } },
          axisLine: { lineStyle: { color: THEME.line } },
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
