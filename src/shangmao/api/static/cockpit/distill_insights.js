/* 商贸Bot（啄客AI）商圈洞察驾驶舱视图（WO-58）
 * 严格约束：100% 纯 DOM API（createElement / createElementNS / textContent），
 * 不拼接 HTML 字符串、不动态执行脚本、不写内联事件、不用系统 Emoji、不引外链。
 * 数据契约：入口接收标准 TabEnvelope（availability / data / disclosure），业务字段只读取
 * 路由归一化后的 `_ui`（见 api/distill_routes.py 模块说明）。
 */
(function (global) {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const API = () => global.SMBAPI;
  const ROW_STEP = 50;
  const BAND_MAX_BUBBLES = 60;
  const LABEL_MAX_BUBBLES = 10;
  const WRITE_ROLES = ["boss", "admin", "ops"];
  const DISTILL_TITLE = "商圈与卖进";

  const KIND_LABELS = {
    star_pillar: "主力利润品",
    high_potential: "高毛利待铺",
    volume_traffic: "走量引流品",
    loss_isolated: "亏损隔离",
    unverified_cost: "成本待核",
  };
  const KIND_ORDER = ["star_pillar", "high_potential", "volume_traffic", "loss_isolated", "unverified_cost"];
  const TRIAGE_LABELS = {
    peer_gap: "同商圈缺口",
    true_churn: "真停购抢救",
    muted_noise: "节庆雨季已排噪",
  };
  const TRIAGE_RANK = { true_churn: 0, peer_gap: 1, muted_noise: 2 };
  const TIER_LABELS = {
    book_verified: "账面可核",
    book_only_rebate_caveat: "返利折让偏高",
    cost_unreliable_disabled: "成本待核",
  };
  const STATUS_LABELS = { pass: "通过", warn: "关注", fail: "未达标", skipped: "跳过" };
  const ZONE_OPTIONS = [
    ["community", "社区商圈"],
    ["campus", "校园商圈"],
    ["scenic", "文旅景区"],
    ["rural_town", "乡镇集市"],
    ["transport_hub", "交通枢纽"],
    ["office_park", "写字楼办公"],
  ];
  // 后端未下发节庆包目录时的兜底名称（正常以 data.festival_pack_catalog 为准）
  const PACK_FALLBACK = [
    ["east_central_monsoon", "东中部季风区"],
    ["south_coastal_typhoon", "南部沿海台风区"],
    ["north_severe_winter", "北部严寒越冬区"],
    ["plateau_dry_wet_tourism", "高原干湿季文旅区"],
  ];
  const DEFAULT_PACK = "east_central_monsoon";
  const READ_ONLY_TEXT = "只读访问令牌不可提交";
  const FALLBACK_ERROR_TEXT = "操作未完成，请稍后重试";
  const PLACEHOLDER_ERROR_RE = /^(?:null|undefined|\[object [^\]]*\]|\{\})$/i;
  const CJK_RE = /[\u3400-\u9fff\uf900-\ufaff]/;
  const WEATHER_LOCK_TEXT = "跨年气温加权已自动锁定零权重";
  const HELP_COPY = {
    module: {
      title: "商圈与卖进怎么看？",
      body: "把同商圈同业态门店放在一起比：先在上方选品池筛出赚钱好品并硬锁亏损品；同群都在卖、本店没进的是「同商圈缺口」；超过自家进货节奏仍未回单的是「真停购」；赶上节庆休市或区县大雨的先「排噪」不打扰。所有数字由已确认单据确定性核算。",
    },
    quadrant: {
      title: "可卖进主品选品池（铺市×毛利与禁推隔离）",
      body: "横轴是同群铺市广度与复购活跃度，纵轴是同单有成本配对的账面净毛利率（已扣真实商品退货）。净毛利不大于 0 的商品落入底部红色隔离区，硬锁禁推；成本行覆盖不足时毛利轴自动禁用，不以 0 冒充毛利。点击气泡可筛选下方与该商品相关的门店。",
    },
    anti_gaming: {
      title: "什么是防「秒点余货还多」消音锁？",
      body: "当日反馈至少 3 次且「余货还多 / 先跳过」占比达到 60%，或反馈余货还多后 7 天内同店同品出现可比的付费净采购，系统对手动反馈降权。异品采购、未指定商品和包装待核仅供复核。业务员端不弹处罚提示，老板端的原停购预警完整保留。",
    },
    weather_lock: {
      title: "气候定级与气温加权",
      body: "一期只做节庆休市与区县连续大雨的排噪宽限。跨年气温热浪加权已自动锁定为零权重，防止过拟合，页面只读展示，不参与任何排序。",
    },
  };

  const view = {
    container: null,
    payload: null,
    ctx: null,
    segment: "all",
    search: "",
    selected: null,
    kindFocus: "",
    rowLimit: ROW_STEP,
    tableHost: null,
    footHost: null,
    modalMask: null,
    popover: null,
    helpBtn: null,
  };

  // ── 基础 DOM 工具 ──
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    Object.keys(attrs || {}).forEach((key) => {
      node.setAttribute(key, String(attrs[key]));
    });
    return node;
  }

  function svgText(x, y, text, cls, anchor) {
    const attrs = { x: x, y: y };
    if (cls) attrs.class = cls;
    if (anchor) attrs["text-anchor"] = anchor;
    const node = svgEl("text", attrs);
    node.textContent = String(text);
    return node;
  }

  function svgTitle(text) {
    const node = svgEl("title", {});
    node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    if (!node) return;
    if (typeof node.replaceChildren === "function") {
      node.replaceChildren();
      return;
    }
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function inputsUnder(node) {
    const out = [];
    const walk = (current) => {
      (current.childNodes || []).forEach((child) => {
        if (child.tagName === "INPUT") out.push(child);
        walk(child);
      });
    };
    walk(node);
    return out;
  }

  function mount(container, node) {
    if (typeof container.replaceChildren === "function") {
      container.replaceChildren(node);
      return;
    }
    clearNode(container);
    container.appendChild(node);
  }

  function badge(text, tone) {
    return el("span", `ds-badge${tone ? ` ${tone}` : ""}`, text);
  }

  function num(value) {
    if (value == null || value === "" || Number.isNaN(Number(value))) return null;
    return Number(value);
  }

  function fmtInt(value) {
    const n = num(value);
    return n == null ? "—" : n.toLocaleString("zh-CN", { maximumFractionDigits: 0 });
  }

  function fmtQty(value) {
    const n = num(value);
    if (n == null) return "—";
    return Number.isInteger(n) ? String(n) : n.toFixed(1);
  }

  function fmtWan(cents) {
    const n = num(cents);
    if (n == null) return "待核";
    const sign = n < 0 ? "-" : "";
    const yuan = Math.abs(n) / 100;
    if (yuan >= 100000000) return `${sign}¥${(yuan / 100000000).toFixed(2)}亿`;
    if (yuan >= 10000) return `${sign}¥${(yuan / 10000).toFixed(2)}万`;
    return `${sign}¥${yuan.toLocaleString("zh-CN", { maximumFractionDigits: 0 })}`;
  }

  function fmtPct(value) {
    const n = num(value);
    return n == null ? "待核" : `${n.toFixed(1)}%`;
  }

  function fmtFact(fact) {
    if (fact.kind === "pct") return fmtPct(fact.value);
    if (fact.kind === "cents") return fmtWan(fact.value);
    return fmtQty(fact.value);
  }

  function dispLen(text) {
    let width = 0;
    for (let i = 0; i < text.length; i += 1) {
      width += text.charCodeAt(i) > 255 ? 2 : 1;
    }
    return width;
  }

  function clamp(value, low, high) {
    return Math.min(high, Math.max(low, value));
  }

  function niceCeil(value) {
    const steps = [5, 10, 15, 20, 25, 30, 40, 50, 80, 100, 200, 500, 1000, 2000, 5000];
    for (let i = 0; i < steps.length; i += 1) {
      if (value <= steps[i]) return steps[i];
    }
    return Math.ceil(value / 5000) * 5000;
  }

  function maxOf(values, fallback) {
    const clean = values.filter((v) => v != null);
    if (!clean.length) return fallback;
    return Math.max.apply(null, clean);
  }

  function zoneLabel(code) {
    const hit = ZONE_OPTIONS.find((pair) => pair[0] === code);
    return hit ? hit[1] : code || "社区商圈";
  }

  function isReadOnlyToken() {
    const ctx = view.ctx || {};
    if (ctx.readOnlyToken === true) return true;
    if (ctx.boot && ctx.boot.read_only_token === true) return true;
    // 岗位本身可写且非演示，服务端却判定不可写：只可能是只读访问令牌
    return (
      !ctx.isDemo &&
      WRITE_ROLES.indexOf(ctx.role) >= 0 &&
      (view.payload || {}).can_write_config === false
    );
  }

  function canWriteConfig() {
    const ctx = view.ctx || {};
    return !ctx.isDemo && !isReadOnlyToken() && WRITE_ROLES.indexOf(ctx.role) >= 0;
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

  function festivalCatalog() {
    const payload = view.payload || {};
    const catalog = payload.festival_pack_catalog;
    const packs = (catalog && Array.isArray(catalog.packs) && catalog.packs) || [];
    return packs
      .filter((pack) => pack && pack.code)
      .map((pack) => ({
        code: String(pack.code),
        name: pack.name || String(pack.code),
        description: pack.description || "",
        optional_festivals: Array.isArray(pack.optional_festivals)
          ? pack.optional_festivals.filter((opt) => opt && opt.key)
          : [],
      }));
  }

  function packOf(code) {
    return festivalCatalog().find((pack) => pack.code === code) || null;
  }

  function packLabel(code) {
    const pack = packOf(code);
    if (pack) return pack.name;
    const hit = PACK_FALLBACK.find((pair) => pair[0] === code);
    return hit ? hit[1] : code || PACK_FALLBACK[0][1];
  }

  function festivalLabel(code, packCode) {
    const pack = packOf(packCode) || {};
    const hit = (pack.optional_festivals || []).find((opt) => opt.key === code);
    return hit ? hit.name : code;
  }

  function festivalMeta(opt) {
    if (!opt) return "";
    const months = Array.isArray(opt.months) ? opt.months : [];
    const grace = num(opt.grace_days);
    if (!months.length || !grace) return "离线占位项，暂不顺延";
    return `${months.join("、")} 月 · 顺延 ${fmtQty(grace)} 天`;
  }

  function isPending() {
    const p = view.payload || {};
    return ((p.availability && p.availability.status) || "") === "engine_pending";
  }

  // ── 说明气泡与弹窗（纯 DOM）──
  function closeHelp() {
    if (view.popover && view.popover.parentNode) {
      view.popover.parentNode.removeChild(view.popover);
    }
    if (view.helpBtn) view.helpBtn.setAttribute("aria-expanded", "false");
    view.popover = null;
    view.helpBtn = null;
  }

  function bindDocumentDismiss() {
    if (global.__smbDsDocBound || typeof document === "undefined") return;
    global.__smbDsDocBound = true;
    if (typeof document.addEventListener !== "function") return;
    document.addEventListener("click", (evt) => {
      if (!view.popover) return;
      const target = evt && evt.target;
      const insidePop = view.popover.contains(target);
      const insideBtn = Boolean(view.helpBtn && view.helpBtn.contains(target));
      if (!insidePop && !insideBtn) closeHelp();
    });
    document.addEventListener("keydown", (evt) => {
      if (evt && evt.key === "Escape") {
        if (view.modalMask) closeModal();
        else closeHelp();
      }
    });
  }

  function openHelp(btn, key) {
    bindDocumentDismiss();
    const spec = HELP_COPY[key];
    if (!spec) return;
    const same = view.helpBtn === btn;
    closeHelp();
    if (same) return;

    const pop = el("div", "ds-help-pop");
    pop.setAttribute("role", "dialog");
    pop.setAttribute("aria-label", spec.title);
    const hd = el("div", "ds-help-pop-hd");
    hd.appendChild(el("span", "", spec.title));
    const closeBtn = el("button", "ds-help-pop-x", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "关闭说明");
    closeBtn.addEventListener("click", (evt) => {
      evt.stopPropagation();
      closeHelp();
    });
    hd.appendChild(closeBtn);
    pop.appendChild(hd);
    pop.appendChild(el("div", "ds-help-pop-body", spec.body));

    if (typeof btn.getBoundingClientRect === "function") {
      const rect = btn.getBoundingClientRect();
      const vw = global.innerWidth || 1280;
      const vh = global.innerHeight || 800;
      const popW = Math.min(320, vw - 24);
      pop.style.left = `${Math.max(12, Math.min(rect.left, vw - popW - 12))}px`;
      const topPos = rect.bottom + 8 + 170 > vh ? Math.max(12, rect.top - 160) : rect.bottom + 8;
      pop.style.top = `${topPos}px`;
    }
    document.body.appendChild(pop);
    btn.setAttribute("aria-expanded", "true");
    view.popover = pop;
    view.helpBtn = btn;
  }

  function makeHelpBtn(key) {
    const btn = el("button", "ds-help-btn", "?");
    btn.type = "button";
    btn.setAttribute("aria-expanded", "false");
    btn.setAttribute("aria-label", (HELP_COPY[key] && HELP_COPY[key].title) || "口径说明");
    btn.addEventListener("click", (evt) => {
      evt.stopPropagation();
      openHelp(btn, key);
    });
    return btn;
  }

  function closeModal() {
    if (view.modalMask && view.modalMask.parentNode) {
      view.modalMask.parentNode.removeChild(view.modalMask);
    }
    view.modalMask = null;
  }

  function openModal(title, bodyNodes, footNodes) {
    closeModal();
    closeHelp();
    const mask = el("div", "ds-modal-mask");
    const box = el("div", "ds-modal");
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-modal", "true");
    box.setAttribute("aria-label", title);
    const hd = el("div", "ds-modal-hd");
    hd.appendChild(el("h3", "", title));
    const closeBtn = el("button", "ds-modal-x", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "关闭");
    closeBtn.addEventListener("click", closeModal);
    hd.appendChild(closeBtn);
    const body = el("div", "ds-modal-body");
    (bodyNodes || []).forEach((node) => {
      if (node) body.appendChild(node);
    });
    box.appendChild(hd);
    box.appendChild(body);
    if (footNodes && footNodes.length) {
      const foot = el("div", "ds-modal-ft");
      footNodes.forEach((node) => {
        if (node) foot.appendChild(node);
      });
      box.appendChild(foot);
    }
    mask.addEventListener("click", (evt) => {
      if (evt && evt.target === mask) closeModal();
    });
    mask.appendChild(box);
    document.body.appendChild(mask);
    view.modalMask = mask;
    if (typeof closeBtn.focus === "function") closeBtn.focus();
    return { mask: mask, body: body };
  }

  function makeLockIcon() {
    const svg = svgEl("svg", {
      viewBox: "0 0 24 24",
      width: "13",
      height: "13",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "1.8",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      "aria-hidden": "true",
    });
    svg.appendChild(svgEl("rect", { x: "4", y: "11", width: "16", height: "10", rx: "2" }));
    svg.appendChild(svgEl("path", { d: "M8 11V7a4 4 0 0 1 8 0v4" }));
    return svg;
  }

  function makeNotice(text, muted) {
    return el("div", `ds-notice${muted ? " is-muted" : ""}`, text);
  }

  // ── 顶部四张基线对齐核心指标卡 ──
  function kpiCard(label, value, unit, sub, badgeNode, danger) {
    const card = el("div", "ds-kpi");
    const hd = el("div", "ds-kpi-hd");
    hd.appendChild(el("span", "ds-kpi-lbl", label));
    if (badgeNode) hd.appendChild(badgeNode);
    const text = String(value);
    const val = el(
      "div",
      `ds-kpi-val${danger ? " is-danger" : ""}${dispLen(text) > 8 ? " is-tight" : ""}`,
    );
    val.appendChild(el("span", "", text));
    if (unit) val.appendChild(el("span", "ds-kpi-unit", unit));
    card.appendChild(hd);
    card.appendChild(val);
    card.appendChild(el("div", "ds-kpi-sub", sub));
    return card;
  }

  function healthKpi(hg) {
    const checks = (hg && hg.checks) || [];
    const passCount = checks.filter((item) => item && item.status === "pass").length;
    let value = "待体检";
    let tone = "";
    let sub = "五连体检组件尚未就绪，就绪后自动点亮";
    if (hg) {
      const tier = hg.cost_trust_tier || "";
      value = TIER_LABELS[tier] || "已体检";
      if (tier === "cost_unreliable_disabled") tone = "is-danger";
      else if (tier === "book_only_rebate_caveat") tone = "is-warn";
      else if (tier === "book_verified") tone = "is-ok";
      sub = checks.length
        ? `${passCount} / ${checks.length} 项通过 · ${WEATHER_LOCK_TEXT}`
        : WEATHER_LOCK_TEXT;
    }
    return kpiCard(
      "五连数据体检与气候定级",
      value,
      "",
      sub,
      badge(tone === "is-danger" ? "成本待核" : "五连体检", tone),
      false,
    );
  }

  function buildKpis(p) {
    const k = p.kpi || {};
    const pending = isPending();
    const fin = p.metric_basis === "margin";
    const count = (value) => (pending ? "—" : fmtInt(value));
    const unit = pending ? "" : "家";
    const grid = el("div", "ds-kpis");

    let gapSub;
    let gapBadge;
    if (pending) {
      gapSub = "计算组件尚未就绪";
      gapBadge = badge("待就绪", "");
    } else if (fin) {
      gapSub =
        k.peer_gap_value_cents != null
          ? `可补毛利额约 ${fmtWan(k.peer_gap_value_cents)}`
          : "同群门店都在卖、本店还没进的品";
      gapBadge = badge("毛利口径", "is-brand");
    } else {
      gapSub =
        k.peer_gap_qty != null
          ? `可补约 ${fmtQty(k.peer_gap_qty)} 箱`
          : "按箱数口径统计，不含毛利";
      gapBadge = badge("箱数口径", "");
    }
    grid.appendChild(
      kpiCard("同商圈可补空间", count(k.peer_gap_store_count), unit, gapSub, gapBadge, false),
    );

    grid.appendChild(
      kpiCard(
        "真停购高危抢救老店",
        count(k.true_churn_store_count),
        unit,
        pending ? "计算组件尚未就绪" : "已剔除节庆休市与雨季顺延，优先安排回访",
        badge("优先抢救", "is-danger"),
        true,
      ),
    );

    grid.appendChild(
      kpiCard(
        "节庆 / 大雨排噪免打扰",
        count(k.muted_noise_store_count),
        unit,
        pending ? "计算组件尚未就绪" : "节庆休市与区县大雨已顺延宽限，暂不打扰",
        badge("已排噪", "is-ok"),
        false,
      ),
    );

    grid.appendChild(healthKpi(pending ? null : p.health_gate));
    return grid;
  }

  // ── 四象限气泡图（纯 SVG）──
  function splitPoints(p) {
    const points = ((p.quadrant && p.quadrant.points) || [])
      .map((item) => item && item._ui)
      .filter(Boolean);
    const costDisabled = p.metric_basis === "cost_disabled";
    const fin = p.metric_basis === "margin";
    const isLoss = (u) => u.quadrant === "loss_isolated";
    // 「成本待核」只在毛利口径下进隔离带；箱数口径（纵轴为复购活跃度）照常落点
    const isBanded = (u) =>
      !isLoss(u) &&
      (costDisabled ||
        (fin && u.quadrant === "unverified_cost") ||
        u.x == null ||
        u.y == null);
    return {
      points: points,
      loss: points.filter(isLoss),
      unverified: points.filter(isBanded),
      plotted: points.filter((u) => !isLoss(u) && !isBanded(u)),
    };
  }

  function bubbleRadius(u, maxSize) {
    const size = num(u.size_value);
    if (size == null || size <= 0 || !maxSize) return 6;
    return 5 + 9 * Math.sqrt(clamp(size / maxSize, 0, 1));
  }

  function bubbleTitle(u) {
    const parts = [`${u.label} · ${KIND_LABELS[u.quadrant] || u.quadrant}`];
    (u.facts || []).forEach((fact) => parts.push(`${fact.label} ${fmtFact(fact)}`));
    if (u.quadrant === "loss_isolated") parts.push("负毛利，硬锁禁推");
    return parts.join("；");
  }

  function buildBubble(u, cx, cy, r) {
    const circle = svgEl("circle", {
      cx: cx.toFixed(1),
      cy: cy.toFixed(1),
      r: r.toFixed(1),
      class: `ds-qz-bubble ds-qz-k-${u.quadrant}`,
      role: "button",
      tabindex: "0",
      "aria-label": bubbleTitle(u),
    });
    circle.appendChild(svgTitle(bubbleTitle(u)));
    if (view.selected === u) circle.classList.add("is-selected");
    if (view.kindFocus && view.kindFocus !== u.quadrant) circle.classList.add("is-dim");
    const activate = () => {
      view.selected = view.selected === u ? null : u;
      view.rowLimit = ROW_STEP;
      paint();
    };
    circle.addEventListener("click", activate);
    circle.addEventListener("keydown", (evt) => {
      if (evt && (evt.key === "Enter" || evt.key === " ")) {
        evt.preventDefault();
        activate();
      }
    });
    return circle;
  }

  function buildBandedRow(host, items, yMid, xStart, xEnd) {
    const shown = items.slice(0, BAND_MAX_BUBBLES);
    const maxSize = shown.reduce((acc, u) => Math.max(acc, num(u.size_value) || 0), 0);
    const span = shown.length > 1 ? (xEnd - xStart) / (shown.length - 1) : 0;
    shown.forEach((u, idx) => {
      const cx = shown.length > 1 ? xStart + span * idx : (xStart + xEnd) / 2;
      const cy = yMid + ((idx % 3) - 1) * 5;
      host.appendChild(buildBubble(u, cx, cy, Math.min(bubbleRadius(u, maxSize), 13)));
    });
    if (items.length > shown.length) {
      host.appendChild(svgText(xEnd + 4, yMid + 4, `+${items.length - shown.length}`, "ds-qz-tick", "end"));
    }
  }

  function buildQuadrantSvg(p) {
    const W = 760;
    const padL = 56;
    const x1 = W - 16;
    const top = 28;
    // 主绘图区取接近方形：双栏布局下与右栏等高，气泡纵向间距更易读
    const plotB = 556;
    const groups = splitPoints(p);
    const labels = (p.quadrant && p.quadrant.axis_labels) || {};
    const fin = p.metric_basis === "margin";
    const summary = (p.quadrant && p.quadrant.summary) || {};
    const svg = svgEl("svg", {
      viewBox: "0 0 760 452",
      class: "ds-quadrant",
      role: "img",
      "aria-label": "可卖进主品选品池气泡图，底部为负毛利亏损隔离区",
    });

    svg.appendChild(
      svgEl("rect", { x: padL, y: top, width: x1 - padL, height: plotB - top, class: "ds-qz-frame" }),
    );

    const xs = groups.plotted.map((u) => num(u.x) || 0);
    const ys = groups.plotted.map((u) => num(u.y) || 0);
    const xPct = xs.every((v) => v >= 0 && v <= 100);
    const yPct = ys.every((v) => v >= 0 && v <= 100);
    const maxX = xPct ? 100 : niceCeil(maxOf(xs, 1));
    const maxY = yPct ? niceCeil(Math.max(5, maxOf(ys, 5))) : niceCeil(maxOf(ys, 1));
    const unitX = xPct ? "%" : "";
    const unitY = yPct ? "%" : "";
    const px = (v) => padL + (clamp(v, 0, maxX) / maxX) * (x1 - padL);
    const py = (v) => plotB - (clamp(v, 0, maxY) / maxY) * (plotB - top);

    [0.25, 0.5, 0.75].forEach((ratio) => {
      svg.appendChild(
        svgEl("line", {
          x1: padL + (x1 - padL) * ratio,
          y1: top,
          x2: padL + (x1 - padL) * ratio,
          y2: plotB,
          class: "ds-qz-grid",
        }),
      );
      svg.appendChild(
        svgEl("line", {
          x1: padL,
          y1: plotB - (plotB - top) * ratio,
          x2: x1,
          y2: plotB - (plotB - top) * ratio,
          class: "ds-qz-grid",
        }),
      );
    });

    if (groups.plotted.length) {
      const xm = num(p.quadrant && p.quadrant.x_median);
      const ym = num(p.quadrant && p.quadrant.y_median);
      if (xm != null) {
        const line = svgEl("line", {
          x1: px(xm),
          y1: top,
          x2: px(xm),
          y2: plotB,
          class: "ds-qz-median",
        });
        line.appendChild(svgTitle(`同群中位线 ${fmtPct(xm)}`));
        svg.appendChild(line);
      }
      if (ym != null) {
        const line = svgEl("line", {
          x1: padL,
          y1: py(ym),
          x2: x1,
          y2: py(ym),
          class: "ds-qz-median",
        });
        line.appendChild(svgTitle(`中位线 ${fmtPct(ym)}`));
        svg.appendChild(line);
      }
    }

    const cornerTop = fin ? "高毛利" : "复购活跃";
    const cornerBottom = fin ? "薄利" : "低复购";
    svg.appendChild(svgText(padL + 14, top + 20, `${cornerTop} · 铺市不足`, "ds-qz-corner"));
    svg.appendChild(svgText(x1 - 14, top + 20, `广铺市 · ${cornerTop}`, "ds-qz-corner", "end"));
    svg.appendChild(svgText(padL + 14, plotB - 12, `${cornerBottom} · 小众品`, "ds-qz-corner"));
    svg.appendChild(svgText(x1 - 14, plotB - 12, `广铺市 · ${cornerBottom}走量`, "ds-qz-corner", "end"));

    const yTitle = labels.y || (fin ? "账面净毛利率" : "条件复购活跃度");
    svg.appendChild(svgText(padL, top - 10, `${yTitle}${unitY ? "（%）" : ""}`, "ds-qz-axis-title"));
    svg.appendChild(
      svgText(x1, plotB + 38, `${labels.x || "同群铺市广度"}${unitX ? "（%）" : ""}`, "ds-qz-axis-title", "end"),
    );
    [0, 0.25, 0.5, 0.75, 1].forEach((ratio) => {
      const tickY = Math.round(maxY * ratio * 100) / 100;
      const tickX = Math.round(maxX * ratio * 100) / 100;
      svg.appendChild(svgText(padL - 8, py(maxY * ratio) + 3.5, `${tickY}${unitY}`, "ds-qz-tick", "end"));
      const anchor = ratio === 0 ? "start" : ratio === 1 ? "end" : "middle";
      svg.appendChild(svgText(px(maxX * ratio), plotB + 18, `${tickX}${unitX}`, "ds-qz-tick", anchor));
    });

    const maxSize = groups.points.reduce((acc, u) => Math.max(acc, num(u.size_value) || 0), 0);
    const bubbles = groups.plotted.map((u) => ({
      u: u,
      cx: px(num(u.x) || 0),
      cy: py(num(u.y) || 0),
      r: bubbleRadius(u, maxSize),
    }));
    bubbles
      .slice()
      .sort((a, b) => b.r - a.r)
      .forEach((item) => {
        svg.appendChild(buildBubble(item.u, item.cx, item.cy, item.r));
      });
    groups.plotted
      .slice()
      .sort((a, b) => (num(b.size_value) || 0) - (num(a.size_value) || 0))
      .slice(0, LABEL_MAX_BUBBLES)
      .forEach((u) => {
        const hit = bubbles.find((item) => item.u === u);
        if (!hit) return;
        const text = String(u.label || "");
        const short = text.length > 8 ? `${text.slice(0, 8)}…` : text;
        const onRight = hit.cx < x1 - 110;
        const label = svgText(
          onRight ? hit.cx + hit.r + 3 : hit.cx - hit.r - 3,
          hit.cy + 3.5,
          short,
          "ds-qz-label",
          onRight ? "start" : "end",
        );
        svg.appendChild(label);
      });

    if (!groups.plotted.length) {
      const watermark =
        p.metric_basis === "cost_disabled"
          ? "毛利轴已禁用：成本行覆盖不足，不以 0 冒充毛利"
          : "当前区间暂无可判读的主品坐标";
      svg.appendChild(
        svgText((padL + x1) / 2, (top + plotB) / 2, watermark, "ds-qz-watermark", "middle"),
      );
    }

    const lossTop = plotB + 50;
    const lossH = 46;
    const lossMid = lossTop + lossH / 2;
    svg.appendChild(
      svgEl("rect", { x: padL, y: lossTop, width: x1 - padL, height: lossH, class: "ds-qz-band-loss" }),
    );
    svg.appendChild(
      svgText(padL + 10, lossMid + 4, "负毛利亏损隔离区 · 硬锁禁推", "ds-qz-band-label ds-qz-band-loss-label"),
    );
    svg.appendChild(
      svgText(x1 - 10, lossMid + 4, `${fmtInt(summary.loss_isolated || 0)} 款`, "ds-qz-band-label ds-qz-band-loss-label", "end"),
    );
    buildBandedRow(svg, groups.loss, lossMid, padL + 196, x1 - 64);

    let totalH = lossTop + lossH + 14;
    if (groups.unverified.length) {
      const unvTop = lossTop + lossH + 8;
      const unvH = 38;
      const unvMid = unvTop + unvH / 2;
      svg.appendChild(
        svgEl("rect", { x: padL, y: unvTop, width: x1 - padL, height: unvH, class: "ds-qz-band-unverified" }),
      );
      svg.appendChild(
        svgText(padL + 10, unvMid + 4, "成本待核 · 暂不判毛利", "ds-qz-band-label ds-qz-band-unverified-label"),
      );
      svg.appendChild(
        svgText(x1 - 10, unvMid + 4, `${fmtInt(groups.unverified.length)} 款`, "ds-qz-band-label ds-qz-band-unverified-label", "end"),
      );
      buildBandedRow(svg, groups.unverified, unvMid, padL + 150, x1 - 64);
      totalH = unvTop + unvH + 14;
    }
    svg.setAttribute("viewBox", `0 0 ${W} ${totalH}`);
    return svg;
  }

  function buildLegend() {
    const legend = el("div", "ds-qz-legend");
    KIND_ORDER.forEach((kind) => {
      const item = el("span", "ds-qz-legend-item");
      item.appendChild(el("span", `ds-qz-legend-dot k-${kind}`));
      item.appendChild(el("span", "", KIND_LABELS[kind]));
      legend.appendChild(item);
    });
    return legend;
  }

  function buildSelectedBar() {
    const u = view.selected;
    const bar = el("div", "ds-selected-bar");
    bar.appendChild(el("span", "", "已选商品："));
    bar.appendChild(el("b", "", u.label));
    let factCount = 0;
    const facts = el("span", "ds-selected-facts");
    (u.facts || []).forEach((fact) => {
      factCount += 1;
      facts.appendChild(el("span", "", `${fact.label} ${fmtFact(fact)}`));
    });
    if (factCount) bar.appendChild(facts);
    bar.appendChild(el("span", "ds-panel-desc", "下方清单只显示提到该商品的门店"));
    const clearBtn = el("button", "ds-btn ds-btn-ghost", "清除筛选");
    clearBtn.type = "button";
    clearBtn.addEventListener("click", () => {
      view.selected = null;
      paint();
    });
    bar.appendChild(clearBtn);
    return bar;
  }

  function buildQuadSummary(p) {
    const summary = (p.quadrant && p.quadrant.summary) || {};
    const pending = isPending();
    const bar = el("div", "ds-quad-summary");
    KIND_ORDER.forEach((kind) => {
      const active = view.kindFocus === kind;
      const chip = el(
        "button",
        `ds-quad-chip${kind === "loss_isolated" ? " is-loss" : ""}${active ? " is-active" : ""}`,
      );
      chip.type = "button";
      chip.appendChild(el("span", "ds-quad-chip-name", KIND_LABELS[kind]));
      chip.appendChild(el("span", "ds-quad-chip-num", pending ? "—" : fmtInt(summary[kind] || 0)));
      chip.setAttribute("aria-pressed", active ? "true" : "false");
      chip.addEventListener("click", () => {
        view.kindFocus = active ? "" : kind;
        paint();
      });
      bar.appendChild(chip);
    });
    return bar;
  }

  function buildChartPanel(p) {
    const panel = el("div", "ds-panel ds-panel-chart");
    const hd = el("div", "ds-panel-hd");
    const h3 = el("h3", "", "可卖进主品选品池");
    h3.appendChild(makeHelpBtn("quadrant"));
    hd.appendChild(h3);
    const basis = p.metric_basis;
    hd.appendChild(
      badge(
        basis === "margin" ? "毛利口径" : basis === "cost_disabled" ? "毛利轴已禁用" : "箱数口径",
        basis === "margin" ? "is-brand" : basis === "cost_disabled" ? "is-danger" : "",
      ),
    );
    panel.appendChild(hd);
    panel.appendChild(
      el(
        "div",
        "ds-panel-desc",
        "筛出高毛利可推好品、底部红色隔离带硬锁负毛利亏损品禁推；点击气泡可筛选下方待卖进门店。",
      ),
    );
    const host = el("div", "ds-chart-host");
    host.appendChild(buildQuadrantSvg(p));
    panel.appendChild(host);
    panel.appendChild(buildLegend());
    if (view.selected) panel.appendChild(buildSelectedBar());
    panel.appendChild(buildQuadSummary(p));
    return panel;
  }

  // ── 右栏：防消音监控、五连体检、片区配置 ──
  function buildAntiGaming(p) {
    const wrap = el("div");
    const ag = p.anti_gaming;
    if (!ag) {
      wrap.appendChild(
        el("div", "ds-cfg-empty", "一线防消音监控尚未就绪，就绪后自动显示每位业务员的消音占比。"),
      );
      return wrap;
    }
    const reps = (ag.reps || []).map((item) => item && item._ui).filter(Boolean);
    const downgraded = reps.filter((u) => u.downgraded).length;
    const summary = el("div", "ds-ag-summary");
    if (ag.as_of_date) summary.appendChild(el("span", "", `截至 ${ag.as_of_date}`));
    summary.appendChild(el("span", "", `${reps.length} 名业务员已纳入监控`));
    summary.appendChild(el("span", "", `${downgraded} 人已降权，改按 ${ag.fallback_window_days || 28} 天实单兜底`));
    wrap.appendChild(summary);

    const list = el("div", "ds-ag-list");
    if (!reps.length) {
      list.appendChild(el("div", "ds-cfg-empty", "当前还没有业务员提交进店反馈。"));
    }
    reps.forEach((u) => {
      const ratio = num(u.muted_ratio_pct) || 0;
      const row = el("div", `ds-ag-row${u.downgraded ? " is-down" : ""}`);
      row.appendChild(el("span", "ds-ag-name", u.rep_name));
      const meter = el("div", "ds-ag-meter");
      const track = el("div", "ds-ag-track");
      const fill = el("div", `ds-ag-fill${u.downgraded ? " is-down" : ""}`);
      fill.style.width = `${clamp(ratio, 0, 100)}%`;
      track.appendChild(fill);
      track.appendChild(el("span", "ds-ag-mark"));
      meter.appendChild(track);
      const muted = fmtInt(u.muted_count);
      const total = fmtInt(u.total_count);
      meter.appendChild(el("span", "ds-ag-meta", `消音 ${muted} / ${total} 次 · ${fmtPct(ratio)}`));
      if (u.contradicted_stock_plenty_count != null) {
        meter.appendChild(el("span", "ds-ag-meta", `同店同品反证 ${fmtInt(u.contradicted_stock_plenty_count)} 次`));
      }
      const clues = [
        ["异品采购", u.other_product_clue_count], ["包装待核", u.unknown_pack_count],
        ["未指定商品", u.unscoped_stock_plenty_count],
      ].filter(([, count]) => count > 0).map(([name, count]) => `${name} ${fmtInt(count)} 次`);
      if (clues.length) meter.appendChild(el("span", "ds-ag-meta", `仅供复核 · ${clues.join(" / ")}`));
      row.appendChild(meter);
      row.appendChild(
        u.downgraded
          ? badge("已降权 · 回退 28 天实单核验", "is-danger")
          : badge("正常", "is-ok"),
      );
      list.appendChild(row);
    });
    wrap.appendChild(list);
    return wrap;
  }

  function buildHealth(p) {
    const wrap = el("div");
    const hg = p.health_gate;
    if (!hg) {
      wrap.appendChild(el("div", "ds-cfg-empty", "五连数据体检尚未就绪，就绪后自动显示体检结论。"));
      return wrap;
    }
    const notes = hg.notes || [];
    notes.forEach((note) => wrap.appendChild(makeNotice(note, false)));
    const list = el("div", "ds-hg-list");
    const checks = hg.checks || [];
    if (!checks.length) {
      list.appendChild(el("div", "ds-cfg-empty", "本期暂无体检项。"));
    }
    const fmtMetric = (kind, value) => {
      const n = num(value);
      if (n == null) return "";
      return kind === "num" ? fmtInt(n) : fmtPct(n);
    };
    checks.forEach((check) => {
      const status = check && STATUS_LABELS[check.status] ? check.status : "skipped";
      const row = el("div", "ds-hg-row");
      row.appendChild(el("span", `ds-hg-dot s-${status}`));
      row.appendChild(el("span", "ds-hg-label", (check && check.label) || "体检项"));
      row.appendChild(el("span", `ds-hg-state s-${status}`, STATUS_LABELS[status]));
      const value = check && check.value != null ? num(check.value) : null;
      const detailParts = [];
      if (check && check.detail) detailParts.push(String(check.detail));
      // 归一化指标优先：百分比 / 条数按后端给定的格式展示；没有指标时才退回主展示值
      const facts = check && Array.isArray(check.facts) ? check.facts : [];
      let factCount = 0;
      facts.forEach((fact) => {
        if (!fact || !fact.label) return;
        const shown = fmtMetric(fact.kind, fact.value);
        if (!shown) return;
        detailParts.push(`${fact.label} ${shown}`);
        factCount += 1;
      });
      if (!factCount && value != null) {
        detailParts.push(`现值 ${fmtMetric(check && check.value_kind, value) || fmtPct(value)}`);
      }
      if (detailParts.length) {
        row.appendChild(el("span", "ds-hg-detail", detailParts.join(" · ")));
      }
      list.appendChild(row);
    });
    wrap.appendChild(list);
    const lock = el("div", "ds-weather-lock");
    lock.appendChild(makeLockIcon());
    lock.appendChild(
      el("span", "", `${WEATHER_LOCK_TEXT}（防过拟合，一期只读）`),
    );
    lock.appendChild(makeHelpBtn("weather_lock"));
    wrap.appendChild(lock);
    return wrap;
  }

  function collectAreaOptions() {
    const p = view.payload || {};
    const seen = [];
    const push = (value) => {
      const text = String(value || "").trim();
      if (text && seen.indexOf(text) < 0) seen.push(text);
    };
    (p.area_context_configs || []).forEach((cfg) => push(cfg && cfg.area_key));
    allRows().forEach((item) => push(item.ui.area_label));
    return seen;
  }

  function buildConfigList(p) {
    const list = el("div", "ds-cfg-list");
    const configs = p.area_context_configs || [];
    if (!configs.length) {
      list.appendChild(el("div", "ds-cfg-empty", "暂无片区配置，未配置的片区按默认节庆包处理。"));
      return list;
    }
    configs.forEach((cfg) => {
      if (!cfg) return;
      const row = el("div", "ds-cfg-row");
      row.appendChild(el("span", "ds-cfg-area", cfg.area_key));
      row.appendChild(el("span", "", zoneLabel(cfg.zone_type)));
      row.appendChild(el("span", "ds-cfg-pack", packLabel(cfg.festival_pack_code)));
      row.appendChild(el("span", "", cfg.county_adcode ? `区县代码 ${cfg.county_adcode}` : "未绑定区县"));
      const festivals = cfg.enabled_festivals || [];
      row.appendChild(
        el(
          "span",
          "",
          festivals.length
            ? `启用节庆 ${festivals.map((code) => festivalLabel(code, cfg.festival_pack_code)).join("、")}`
            : "未单独启用节庆",
        ),
      );
      row.appendChild(el("span", "", cfg.rain_grace_enabled ? "雨季宽限已开" : "雨季宽限已关"));
      row.appendChild(badge("气温加权已锁定", ""));
      const editBtn = el("button", "ds-btn", "修改");
      editBtn.type = "button";
      if (canWriteConfig()) {
        editBtn.addEventListener("click", () => openConfigModal(cfg));
      } else {
        // 只读访问令牌：按钮保留但禁用，并给出中文原因，不让用户点了才知道不能提交
        editBtn.disabled = true;
        editBtn.title = isReadOnlyToken() ? READ_ONLY_TEXT : "当前身份为只读";
      }
      if (canWriteConfig() || isReadOnlyToken()) row.appendChild(editBtn);
      list.appendChild(row);
    });
    return list;
  }

  function buildMonitorPanel(p) {
    const panel = el("div", "ds-panel");
    const hd = el("div", "ds-panel-hd");
    const h3 = el("h3", "", "一线防「秒点余货还多」消音监控");
    h3.appendChild(makeHelpBtn("anti_gaming"));
    hd.appendChild(h3);
    const down = p.anti_gaming ? p.anti_gaming.downgraded_count || 0 : 0;
    hd.appendChild(
      badge(p.anti_gaming ? `${down} 人已降权` : "未就绪", down > 0 ? "is-danger" : ""),
    );
    panel.appendChild(hd);
    panel.appendChild(
      el(
        "div",
        "ds-panel-desc",
        "同一业务员当日点「余货还多 / 先跳过」达 3 次且占比 60% 以上，或点后 7 天内门店自发补货，即自动降权：手点不计入，改以 28 天已确认付费进货单为准，老板端原停购预警保留。",
      ),
    );
    panel.appendChild(buildAntiGaming(p));

    const hgHd = el("div", "ds-panel-sub-hd");
    hgHd.appendChild(el("span", "", "五连数据体检"));
    const hgWrap = el("div");
    hgWrap.appendChild(buildHealth(p));
    panel.appendChild(hgHd);
    panel.appendChild(hgWrap);

    const cfgHd = el("div", "ds-panel-sub-hd");
    cfgHd.appendChild(el("span", "", "片区节庆 / 区县排噪配置"));
    if (canWriteConfig()) {
      const addBtn = el("button", "ds-btn", "新增片区配置");
      addBtn.type = "button";
      addBtn.addEventListener("click", () => openConfigModal(null));
      cfgHd.appendChild(addBtn);
    } else if (isReadOnlyToken()) {
      const lockedBtn = el("button", "ds-btn", "新增片区配置");
      lockedBtn.type = "button";
      lockedBtn.disabled = true;
      lockedBtn.title = READ_ONLY_TEXT;
      cfgHd.appendChild(lockedBtn);
      cfgHd.appendChild(el("span", "ds-ro-hint", READ_ONLY_TEXT));
    } else {
      cfgHd.appendChild(badge("只读", ""));
    }
    panel.appendChild(cfgHd);
    panel.appendChild(buildConfigList(p));
    return panel;
  }

  function buildMid(p) {
    const mid = el("div", "ds-mid");
    mid.appendChild(buildChartPanel(p));
    mid.appendChild(buildMonitorPanel(p));
    return mid;
  }

  // ── 片区配置弹窗 ──
  function openConfigModal(cfg) {
    const areaField = el("label", "ds-field", "片区名称");
    const areaInput = el("input", "ds-input");
    areaInput.type = "text";
    areaInput.maxLength = 128;
    areaInput.value = cfg ? cfg.area_key : "";
    areaInput.setAttribute("list", "ds-area-options");
    const datalist = el("datalist");
    datalist.id = "ds-area-options";
    collectAreaOptions().forEach((area) => {
      const opt = el("option");
      opt.value = area;
      datalist.appendChild(opt);
    });
    areaField.appendChild(areaInput);
    areaField.appendChild(datalist);

    const zoneField = el("label", "ds-field", "片区类型");
    const zoneSel = el("select", "ds-select");
    ZONE_OPTIONS.forEach(([code, label]) => {
      const opt = el("option", "", label);
      opt.value = code;
      if (cfg && cfg.zone_type === code) opt.selected = true;
      zoneSel.appendChild(opt);
    });
    zoneField.appendChild(zoneSel);

    const countyField = el("label", "ds-field", "区县代码（6 位数字，可留空）");
    const countyInput = el("input", "ds-input");
    countyInput.type = "text";
    countyInput.maxLength = 6;
    countyInput.inputMode = "numeric";
    countyInput.value = cfg && cfg.county_adcode ? cfg.county_adcode : "";
    countyField.appendChild(countyInput);

    const row = el("div", "ds-field-row");
    row.appendChild(zoneField);
    row.appendChild(countyField);

    // 区域气候节庆包：4 个标准包，已保存但不在目录里的包代码原样回显
    const savedPack = (cfg && cfg.festival_pack_code) || DEFAULT_PACK;
    const packField = el("label", "ds-field", "区域气候节庆包");
    const packSel = el("select", "ds-select");
    packSel.setAttribute("aria-label", "区域气候节庆包");
    const packCodes = festivalCatalog().map((pack) => pack.code);
    const packDesc = el("div", "ds-inline-msg", "");
    if (packCodes.indexOf(savedPack) < 0) packCodes.unshift(savedPack);
    packCodes.forEach((code) => {
      const opt = el("option", "", packLabel(code));
      opt.value = code;
      packSel.appendChild(opt);
    });
    packSel.value = savedPack;
    const paintPackDesc = () => {
      const pack = packOf(packSel.value);
      packDesc.textContent = pack && pack.description ? pack.description : "按该区域的离线节庆日历顺延停购观察";
    };
    paintPackDesc();
    packField.appendChild(packSel);
    packField.appendChild(packDesc);

    // 可选节庆：只提供后端白名单内的标准节庆 key 多选；已保存的非标准项原样回显、可移除
    let extras = [];
    const festField = el("div", "ds-field", "可选节庆（按片区实际勾选）");
    const festList = el("div", "ds-fest-list");
    const extraChips = el("div", "ds-chips");
    const festHint = el("div", "ds-inline-msg", "");
    const packOptions = () => {
      const pack = packOf(packSel.value);
      return (pack && pack.optional_festivals) || [];
    };
    const checkedKeys = () =>
      inputsUnder(festList)
        .filter((node) => node.checked)
        .map((node) => node.value);
    const paintFestHint = () => {
      const count = checkedKeys().length + extras.length;
      festHint.textContent = count
        ? `已启用 ${fmtQty(count)} 项节庆`
        : "未勾选则不额外指定节庆，保存后按该节庆包的默认规则排噪";
    };
    const paintFestivals = (checked) => {
      clearNode(festList);
      clearNode(extraChips);
      const options = packOptions();
      if (!options.length) {
        festList.appendChild(el("div", "ds-cfg-empty", "该节庆包暂无可勾选的节庆"));
      }
      options.forEach((opt) => {
        const item = el("label", "ds-fest-item");
        const box = el("input", "ds-fest-check");
        box.type = "checkbox";
        box.value = opt.key;
        box.checked = checked.indexOf(opt.key) >= 0;
        box.addEventListener("change", paintFestHint);
        item.appendChild(box);
        item.appendChild(el("span", "ds-fest-name", opt.name || opt.key));
        item.appendChild(el("small", "ds-fest-meta", festivalMeta(opt)));
        festList.appendChild(item);
      });
      extras.forEach((code) => {
        const chip = el("span", "ds-chip", `已保存 ${festivalLabel(code, packSel.value)}`);
        const x = el("button", "ds-chip-x", "×");
        x.type = "button";
        x.setAttribute("aria-label", `移除 ${code}`);
        x.addEventListener("click", () => {
          const at = extras.indexOf(code);
          if (at >= 0) extras.splice(at, 1);
          paintFestivals(checkedKeys());
        });
        chip.appendChild(x);
        extraChips.appendChild(chip);
      });
      paintFestHint();
    };
    const syncFestivals = (codes) => {
      const keys = packOptions().map((opt) => opt.key);
      extras = codes.filter((code) => keys.indexOf(code) < 0);
      paintFestivals(codes.filter((code) => keys.indexOf(code) >= 0));
    };
    packSel.addEventListener("change", () => {
      paintPackDesc();
      syncFestivals(checkedKeys().concat(extras));
    });
    festField.appendChild(festList);
    festField.appendChild(extraChips);
    festField.appendChild(festHint);
    syncFestivals(cfg && Array.isArray(cfg.enabled_festivals) ? cfg.enabled_festivals.slice() : []);

    const rainField = el("label", "ds-field is-inline");
    const rainChk = el("input");
    rainChk.type = "checkbox";
    rainChk.checked = cfg ? Boolean(cfg.rain_grace_enabled) : true;
    rainField.appendChild(rainChk);
    rainField.appendChild(el("span", "", "区县连续大雨时自动顺延停购观察"));

    const lockLine = el("div", "ds-weather-lock");
    lockLine.appendChild(makeLockIcon());
    lockLine.appendChild(el("span", "", `${WEATHER_LOCK_TEXT}，本期不可调整`));

    const msg = el("div", "ds-inline-msg", "");
    const saveBtn = el("button", "ds-btn ds-btn-primary", "保存配置");
    saveBtn.type = "button";
    const cancelBtn = el("button", "ds-btn", "取消");
    cancelBtn.type = "button";
    cancelBtn.addEventListener("click", closeModal);
    const fail = (text) => {
      msg.className = "ds-inline-msg is-danger";
      msg.textContent = text;
    };
    saveBtn.addEventListener("click", async () => {
      if (!canWriteConfig()) {
        fail(isReadOnlyToken() ? READ_ONLY_TEXT : "当前身份为只读，不能保存配置");
        return;
      }
      const areaKey = areaInput.value.trim();
      const county = countyInput.value.trim();
      if (!areaKey) {
        fail("请填写片区名称");
        return;
      }
      if (county && !/^[0-9]{6}$/.test(county)) {
        fail("区县代码须为 6 位数字");
        return;
      }
      saveBtn.disabled = true;
      msg.className = "ds-inline-msg";
      msg.textContent = "正在保存…";
      try {
        await API().post("/api/workbench/distill-context-config", {
          area_key: areaKey,
          zone_type: zoneSel.value,
          county_adcode: county || null,
          festival_pack_code: packSel.value || DEFAULT_PACK,
          // 未勾选时传空数组：只提交白名单内的标准节庆 key，不混入自由文本
          enabled_festivals: checkedKeys().concat(extras),
          rain_grace_enabled: rainChk.checked,
        });
        closeModal();
        if (view.ctx && typeof view.ctx.reload === "function") view.ctx.reload();
      } catch (err) {
        saveBtn.disabled = false;
        fail(errorText(err));
      }
    });
    openModal(
      "片区节庆与雨季排噪配置",
      [areaField, row, packField, festField, rainField, lockLine, msg],
      [cancelBtn, saveBtn],
    );
  }

  // ── 底部门店机会与真假停购分诊清单 ──
  function allRows() {
    const p = view.payload || {};
    return (((p.triage || {}).rows || [])
      .map((row) => ({ raw: row, ui: row && row._ui }))
      .filter((item) => item.ui));
  }

  function rowSearchText(item) {
    const u = item.ui;
    return [u.customer_name, u.area_label, u.latest_doc_no, u.basis_text, u.gap_summary, u.noise_reason].join(" ");
  }

  function rowMentionsProduct(item, point) {
    const keys = [point.sku, point.label]
      .map((s) => String(s || "").trim())
      .filter((s) => s.length >= 2);
    if (!keys.length) return false;
    let blob = rowSearchText(item);
    try {
      blob = `${JSON.stringify(item.raw)} ${blob}`;
    } catch (_e) {
      blob = rowSearchText(item);
    }
    return keys.some((key) => blob.indexOf(key) >= 0);
  }

  function filteredRows() {
    const rows = allRows();
    const seg = view.segment;
    const query = view.search.trim().toLowerCase();
    return rows
      .filter((item) => {
        if (seg !== "all" && item.ui.triage_kind !== seg) return false;
        if (query && rowSearchText(item).toLowerCase().indexOf(query) < 0) return false;
        if (view.selected && !rowMentionsProduct(item, view.selected)) return false;
        return true;
      })
      .sort(
        (a, b) =>
          (TRIAGE_RANK[a.ui.triage_kind] == null ? 9 : TRIAGE_RANK[a.ui.triage_kind]) -
            (TRIAGE_RANK[b.ui.triage_kind] == null ? 9 : TRIAGE_RANK[b.ui.triage_kind]) ||
          (num(b.ui.days_since_last) || 0) - (num(a.ui.days_since_last) || 0),
      );
  }

  function buildSegments(rows) {
    const seg = el("div", "ds-seg");
    const counts = { all: rows.length, peer_gap: 0, true_churn: 0, muted_noise: 0 };
    rows.forEach((item) => {
      counts[item.ui.triage_kind] = (counts[item.ui.triage_kind] || 0) + 1;
    });
    [
      ["all", "全部"],
      ["peer_gap", "同商圈缺口"],
      ["true_churn", "真停购抢救"],
      ["muted_noise", "节庆雨季已排噪"],
    ].forEach(([key, label]) => {
      const btn = el("button", `ds-seg-btn${view.segment === key ? " is-active" : ""}`);
      btn.type = "button";
      btn.appendChild(el("span", "", label));
      btn.appendChild(el("span", "ds-seg-num", fmtInt(counts[key] || 0)));
      btn.setAttribute("aria-pressed", view.segment === key ? "true" : "false");
      btn.addEventListener("click", () => {
        view.segment = key;
        view.rowLimit = ROW_STEP;
        paint();
      });
      seg.appendChild(btn);
    });
    return seg;
  }

  function td(cls, node) {
    const cell = el("td", cls);
    if (node) cell.appendChild(node);
    return cell;
  }

  function buildGapCell(item, fin) {
    const u = item.ui;
    const wrap = el("div", "ds-store");
    let text = "";
    if (u.triage_kind === "true_churn") {
      text = u.basis_text || u.gap_summary || "已超过自身进货中位间隔仍未回单";
    } else if (u.triage_kind === "muted_noise") {
      text = u.noise_reason ? `${u.noise_reason}，已顺延宽限暂不打扰` : u.basis_text || "节庆或雨季顺延宽限中";
    } else {
      text = u.gap_summary || u.basis_text || "同群门店在卖、本店未进";
    }
    wrap.appendChild(el("span", "", text));
    // 停购 / 排噪门店同时存在同商圈缺口时，缺口商品另起一行补在后面，不覆盖停购原因
    if (u.triage_kind !== "peer_gap" && u.gap_summary) {
      wrap.appendChild(el("small", "", `同商圈缺口：${u.gap_summary}`));
    }
    const extras = el("div", "ds-chips");
    let extraCount = 0;
    if (fin && u.triage_kind === "peer_gap" && u.gap_gp_cents != null) {
      extras.appendChild(badge(`可补毛利 ${fmtWan(u.gap_gp_cents)}`, "is-brand"));
      extraCount += 1;
    }
    if (u.ar_blocked === true) {
      extras.appendChild(badge("欠款暂缓铺货", "is-warn"));
      extraCount += 1;
    }
    if (u.suggested_action) wrap.appendChild(el("small", "", `建议：${u.suggested_action}`));
    if (extraCount) wrap.appendChild(extras);
    return wrap;
  }

  function buildTable(rows) {
    const p = view.payload || {};
    const fin = p.metric_basis === "margin";
    const table = el("table", "ds-table");
    table.setAttribute("aria-label", "同商圈卖进缺口与真假停购分诊清单");
    const thead = el("thead");
    const htr = el("tr");
    ["门店", "片区 / 商圈", "分诊", "距上次进货", "进货中位间隔", "缺口说明", "最近原单", "操作"].forEach((label, idx) => {
      htr.appendChild(el("th", idx === 3 || idx === 4 ? "is-num" : "", label));
    });
    thead.appendChild(htr);
    table.appendChild(thead);
    const tbody = el("tbody");
    if (!rows.length) {
      const tr = el("tr");
      const cell = td("ds-empty", el("span", "", emptyTableText()));
      cell.setAttribute("colspan", "8");
      tr.appendChild(cell);
      tbody.appendChild(tr);
    }
    rows.slice(0, view.rowLimit).forEach((item) => {
      const u = item.ui;
      const tr = el("tr");

      const store = el("div", "ds-store");
      store.appendChild(el("b", "", u.customer_name));
      if (u.latest_order_date) store.appendChild(el("small", "", `最近进货 ${u.latest_order_date}`));
      tr.appendChild(td("", store));
      tr.appendChild(td("", el("span", "", u.area_label || "—")));
      tr.appendChild(
        td(
          "",
          badge(
            TRIAGE_LABELS[u.triage_kind] || u.triage_kind,
            u.triage_kind === "true_churn" ? "is-danger" : u.triage_kind === "peer_gap" ? "is-brand" : "",
          ),
        ),
      );
      tr.appendChild(td("is-num", el("span", "", u.days_since_last == null ? "—" : `${fmtInt(u.days_since_last)} 天`)));
      const interval = el("div", "ds-store");
      const medianDays = u.median_interval_days;
      const intervalText = medianDays == null || medianDays <= 0 ? "—" : `${fmtInt(medianDays)} 天`;
      interval.appendChild(el("span", "", intervalText));
      if (u.extra_grace_days > 0) {
        interval.appendChild(el("small", "", `顺延 +${fmtInt(u.extra_grace_days)} 天`));
      }
      tr.appendChild(td("is-num", interval));
      tr.appendChild(td("is-wrap", buildGapCell(item, fin)));

      const docRef = u.latest_doc_ref || "";
      if (docRef && u.latest_doc_no) {
        const link = el("button", "ds-doc-link", u.latest_doc_no);
        link.type = "button";
        link.setAttribute("title", "查看原单明细");
        link.addEventListener("click", () => {
          if (view.ctx && typeof view.ctx.openDetailLink === "function") view.ctx.openDetailLink(docRef);
        });
        tr.appendChild(td("", link));
      } else {
        tr.appendChild(td("", el("span", "", "—")));
      }

      if (u.customer_id != null) {
        const previewBtn = el("button", "ds-btn", "预览该店手机三卡");
        previewBtn.type = "button";
        previewBtn.addEventListener("click", () => openStoreCardsModal(u));
        tr.appendChild(td("", previewBtn));
      } else {
        tr.appendChild(td("", el("span", "", "—")));
      }
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    return table;
  }

  function emptyTableText() {
    if (isPending()) return "计算组件尚未就绪，暂无门店分诊数据。";
    if (view.selected) return "没有门店提到该商品，可点击「清除筛选」恢复全部。";
    if (view.search.trim()) return "没有匹配的门店，请调整搜索词。";
    return "当前区间没有需要分诊的门店。";
  }

  function buildFoot(total, shown) {
    const foot = el("div", "ds-triage-foot");
    foot.appendChild(el("span", "", `共 ${fmtInt(total)} 家${shown < total ? `，已显示前 ${fmtInt(shown)} 家` : ""}`));
    if (shown < total) {
      const more = el("button", "ds-btn", "显示更多");
      more.type = "button";
      more.addEventListener("click", () => {
        view.rowLimit += ROW_STEP;
        paintTable();
      });
      foot.appendChild(more);
    }
    return foot;
  }

  function paintTable() {
    if (!view.tableHost || !view.footHost) return;
    const rows = filteredRows();
    mount(view.tableHost, buildTable(rows));
    mount(view.footHost, buildFoot(rows.length, Math.min(rows.length, view.rowLimit)));
  }

  function buildTriage(p) {
    const box = el("div", "ds-triage");
    const hd = el("div", "ds-triage-hd");
    const left = el("div");
    const h3 = el("h3", "", "同商圈卖进缺口与真假停购分诊");
    h3.appendChild(makeHelpBtn("module"));
    left.appendChild(h3);
    left.appendChild(el("div", "ds-panel-desc", "真停购优先回访，同商圈缺口按同群体量加权，节庆雨季门店暂不打扰。"));
    hd.appendChild(left);
    const tools = el("div", "ds-triage-tools");
    tools.appendChild(buildSegments(allRows()));
    const search = el("input", "ds-input");
    search.type = "search";
    search.value = view.search;
    search.setAttribute("placeholder", "搜索门店、片区或原单号");
    search.setAttribute("aria-label", "搜索门店、片区或原单号");
    search.addEventListener("input", () => {
      view.search = search.value;
      view.rowLimit = ROW_STEP;
      paintTable();
    });
    tools.appendChild(search);
    hd.appendChild(tools);
    box.appendChild(hd);

    view.tableHost = el("div", "ds-tw");
    view.footHost = el("div");
    box.appendChild(view.tableHost);
    box.appendChild(view.footHost);
    paintTable();
    return box;
  }

  // ── 手机三卡只读预览弹窗 ──
  function buildPreviewCard(ui) {
    const card = el("div", "ds-card");
    const hd = el("div", "ds-card-hd");
    hd.appendChild(el("span", "ds-card-title", ui.title));
    hd.appendChild(badge(ui.kind_label, ""));
    if (ui.implicit_verified_28d === true) hd.appendChild(badge("28 天内已有实单核验", "is-ok"));
    card.appendChild(hd);
    card.appendChild(el("div", "ds-card-basis", `为什么是这家：${ui.basis_text || "系统按同群与进货节奏判断"}`));
    const pitch = el("div", "ds-card-pitch");
    pitch.appendChild(el("span", "", "进店直接这样开口"));
    pitch.appendChild(el("div", "", ui.opening_pitch || "进店先核对货架与库存，再按实际情况反馈。"));
    card.appendChild(pitch);
    return card;
  }

  function renderPreviewCards(body, payload, fallbackText) {
    clearNode(body);
    const cards = [];
    ((payload && payload.stores) || []).forEach((store) => {
      (store.cards || []).forEach((card) => {
        if (card && card._ui) cards.push(card._ui);
      });
    });
    const headText = cards.length
      ? `一店三卡（整店异常已归并） · 共 ${cards.length} 张`
      : (payload && payload.availability && payload.availability.unlock_hint) || fallbackText;
    body.appendChild(el("div", "ds-inline-msg", headText));
    cards.forEach((ui) => body.appendChild(buildPreviewCard(ui)));
  }

  async function openStoreCardsModal(store) {
    const title = `手机三卡预览 · ${store.customer_name}`;
    const modal = openModal(title, [el("div", "ds-empty", "正在读取该店手机三卡…")], null);
    try {
      const payload = await API().get("/api/workbench/distill-visit-cards", {
        customer_id: store.customer_id,
      });
      if (view.modalMask !== modal.mask) return;
      renderPreviewCards(modal.body, payload, "该店当前没有需要跟进的三卡。");
    } catch (err) {
      if (view.modalMask !== modal.mask) return;
      clearNode(modal.body);
      modal.body.appendChild(el("div", "ds-inline-msg is-danger", errorText(err)));
    }
  }

  // ── 整体绘制 ──
  function buildLocked(p) {
    const wrap = el("div", "ds-wrap");
    const panel = el("div", "ds-panel");
    const hd = el("div", "ds-panel-hd");
    hd.appendChild(el("h3", "", DISTILL_TITLE));
    panel.appendChild(hd);
    const av = p.availability || {};
    panel.appendChild(
      el(
        "div",
        "ds-panel-desc",
        av.unlock_hint || "请先导入销售订单、销售商品明细、客户档案与商品主档。",
      ),
    );
    const bar = el("div", "ds-triage-tools");
    bar.style.marginTop = "10px";
    const btn = el("button", "ds-btn", "查看开通路径");
    btn.type = "button";
    btn.addEventListener("click", () => {
      if (view.ctx && typeof view.ctx.openLockedTabGuide === "function") {
        view.ctx.openLockedTabGuide({ id: "distill-insights", title: DISTILL_TITLE });
      }
    });
    bar.appendChild(btn);
    panel.appendChild(bar);
    wrap.appendChild(panel);
    return wrap;
  }

  function buildView() {
    const p = view.payload || {};
    const status = (p.availability && p.availability.status) || "";
    if (status === "locked") return buildLocked(p);
    const wrap = el("div", "ds-wrap");
    if (p.notice) wrap.appendChild(makeNotice(p.notice, status === "engine_pending"));
    wrap.appendChild(buildKpis(p));
    wrap.appendChild(buildMid(p));
    wrap.appendChild(buildTriage(p));
    return wrap;
  }

  function paint() {
    if (!view.container) return;
    mount(view.container, buildView());
  }

  function render(container, env, ctx) {
    closeModal();
    closeHelp();
    bindDocumentDismiss();
    view.container = container;
    view.payload = (env && env.data) || env || {};
    view.ctx = ctx || {};
    view.segment = "all";
    view.search = "";
    view.selected = null;
    view.kindFocus = "";
    view.rowLimit = ROW_STEP;
    view.tableHost = null;
    view.footHost = null;
    if (!env) {
      mount(container, el("div", "ds-empty", "商圈与卖进数据尚未加载，请刷新后重试。"));
      return;
    }
    paint();
  }

  function buildRequestParams(baseFilters, extra) {
    return Object.assign({}, baseFilters || {}, extra || {});
  }

  function closeOverlays() {
    closeModal();
    closeHelp();
  }

  function resetTransientState() {
    view.segment = "all";
    view.search = "";
    view.selected = null;
    view.kindFocus = "";
    view.rowLimit = ROW_STEP;
    closeOverlays();
  }

  global.SMBDistillInsights = {
    render: render,
    paint: paint,
    closeOverlays: closeOverlays,
    buildRequestParams: buildRequestParams,
    resetTransientState: resetTransientState,
    KIND_LABELS: KIND_LABELS,
    TRIAGE_LABELS: TRIAGE_LABELS,
    WEATHER_LOCK_TEXT: WEATHER_LOCK_TEXT,
    _fmtWan: fmtWan,
    _fmtPct: fmtPct,
  };
})(window);
