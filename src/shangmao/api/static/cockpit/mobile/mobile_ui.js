/* 商贸Bot 移动端纯 DOM 基础组件库（零 innerHTML / 零 eval / 零外链） */
(function (global) {
  "use strict";

  const ROLE_LABELS = {
    boss: "老板",
    admin: "管理员",
    finance: "财务",
    scm: "供应链",
    ops: "运营",
    sales: "业务员",
  };

  const TAB_ICONS = {
    overview: "overview",
    "target-profit": "target-profit",
    weekly: "weekly",
    operations: "operations",
    products: "products",
    efficiency: "efficiency",
    "data-ontology": "data-ontology",
    finance: "finance",
    procurement: "procurement",
    fulfillment: "fulfillment",
    "expenses-roi": "expenses-roi",
  };

  const SVG_NS = "http://www.w3.org/2000/svg";
  const ICON_SPECS = {
    overview: [
      ["rect", { x: "3", y: "3", width: "7", height: "7", rx: "1.5" }],
      ["rect", { x: "14", y: "3", width: "7", height: "7", rx: "1.5" }],
      ["rect", { x: "3", y: "14", width: "7", height: "7", rx: "1.5" }],
      ["rect", { x: "14", y: "14", width: "7", height: "7", rx: "1.5" }],
    ],
    "target-profit": [
      ["circle", { cx: "12", cy: "12", r: "9" }],
      ["circle", { cx: "12", cy: "12", r: "5" }],
      ["circle", { cx: "12", cy: "12", r: "1.5" }],
    ],
    weekly: [
      ["rect", { x: "3", y: "4", width: "18", height: "18", rx: "2" }],
      ["line", { x1: "16", y1: "2", x2: "16", y2: "6" }],
      ["line", { x1: "8", y1: "2", x2: "8", y2: "6" }],
      ["line", { x1: "3", y1: "10", x2: "21", y2: "10" }],
    ],
    operations: [
      ["path", { d: "M3 9l1.5-5h15L21 9" }],
      ["path", { d: "M3 9a3 3 0 0 0 6 0 3 3 0 0 0 6 0 3 3 0 0 0 6 0" }],
      ["path", { d: "M5 12v8h14v-8" }],
      ["path", { d: "M10 20v-5h4v5" }],
    ],
    products: [
      ["path", { d: "M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z" }],
      ["polyline", { points: "3.27 6.96 12 12.01 20.73 6.96" }],
      ["line", { x1: "12", y1: "22.08", x2: "12", y2: "12" }],
    ],
    efficiency: [
      ["path", { d: "M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2" }],
      ["circle", { cx: "9", cy: "7", r: "4" }],
      ["path", { d: "M23 21v-2a4 4 0 0 0-3-3.87" }],
      ["path", { d: "M16 3.13a4 4 0 0 1 0 7.75" }],
    ],
    "data-ontology": [
      ["ellipse", { cx: "12", cy: "5", rx: "9", ry: "3" }],
      ["path", { d: "M21 12c0 1.66-4 3-9 3s-9-1.34-9-3" }],
      ["path", { d: "M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5" }],
    ],
    finance: [
      ["rect", { x: "2", y: "5", width: "20", height: "14", rx: "2" }],
      ["line", { x1: "2", y1: "10", x2: "22", y2: "10" }],
    ],
    procurement: [
      ["path", { d: "M6 2L3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z" }],
      ["line", { x1: "3", y1: "6", x2: "21", y2: "6" }],
      ["path", { d: "M16 10a4 4 0 0 1-8 0" }],
    ],
    fulfillment: [
      ["rect", { x: "1", y: "3", width: "15", height: "13", rx: "1.5" }],
      ["polygon", { points: "16 8 20 8 23 11 23 16 16 16 16 8" }],
      ["circle", { cx: "5.5", cy: "18.5", r: "2.5" }],
      ["circle", { cx: "18.5", cy: "18.5", r: "2.5" }],
    ],
    "expenses-roi": [
      ["polyline", { points: "22 7 13.5 15.5 8.5 10.5 2 17" }],
      ["polyline", { points: "16 7 22 7 22 13" }],
    ],
    pulse: [
      ["polyline", { points: "22 12 18 12 15 21 9 3 6 12 2 12" }],
    ],
    sparkle: [
      ["path", { d: "M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3z" }],
    ],
    shield: [
      ["path", { d: "M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" }],
    ],
    copy: [
      ["rect", { x: "9", y: "9", width: "13", height: "13", rx: "2" }],
      ["path", { d: "M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" }],
    ],
    check: [
      ["polyline", { points: "20 6 9 17 4 12" }],
    ],
    monitor: [
      ["rect", { x: "2", y: "3", width: "20", height: "14", rx: "2" }],
      ["line", { x1: "8", y1: "21", x2: "16", y2: "21" }],
      ["line", { x1: "12", y1: "17", x2: "12", y2: "21" }],
    ],
    blocks: [
      ["rect", { x: "3", y: "3", width: "8", height: "8", rx: "1.5" }],
      ["rect", { x: "13", y: "3", width: "8", height: "8", rx: "1.5" }],
      ["rect", { x: "3", y: "13", width: "8", height: "8", rx: "1.5" }],
      ["path", { d: "M17 13v8M13 17h8" }],
    ],
    lock: [
      ["rect", { x: "3", y: "11", width: "18", height: "11", rx: "2" }],
      ["path", { d: "M7 11V7a5 5 0 0 1 10 0v4" }],
    ],
    chart: [
      ["line", { x1: "18", y1: "20", x2: "18", y2: "10" }],
      ["line", { x1: "12", y1: "20", x2: "12", y2: "4" }],
      ["line", { x1: "6", y1: "20", x2: "6", y2: "14" }],
    ],
  };

  function makeIcon(name, size) {
    const px = Number(size || 16);
    if (typeof document.createElementNS !== "function") {
      return el("span", "m-svg-fallback");
    }
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", String(px));
    svg.setAttribute("height", String(px));
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.8");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    const shapes = ICON_SPECS[name] || ICON_SPECS.chart;
    shapes.forEach(([tag, attrs]) => {
      const node = document.createElementNS(SVG_NS, tag);
      Object.keys(attrs).forEach((k) => node.setAttribute(k, attrs[k]));
      svg.appendChild(node);
    });
    return svg;
  }

  function makeIconBtn(cls, iconName, label, iconSize) {
    const btn = el("button", cls);
    btn.type = "button";
    if (iconName) btn.appendChild(makeIcon(iconName, iconSize || 14));
    if (label) btn.appendChild(el("span", "", label));
    return btn;
  }

  const BIZ_TAB_TITLES = {
    overview: "总览",
    "target-profit": "目标与毛利",
    weekly: "周度看板",
    operations: "门店与区域",
    products: "商品动销",
    efficiency: "人效排行",
    finance: "毛利与应收",
    procurement: "库存与采购",
    fulfillment: "仓配与盘点",
    "expenses-roi": "费用与返利",
    "data-ontology": "数据健康",
    "distill-insights": "商圈与卖进",
  };

  const BIZ_TAB_DESCS = {
    "target-profit": "品牌任务达成、前台毛利标准、厂投底线与个人进度",
    weekly: "自然周节奏、残周日均折算与下滑预警",
    "distill-insights": "可卖进选品池、同商圈补货缺口与节雨排噪停购抢救",
    efficiency: "团队与个人开单产出、开单率与单店产值",
    finance: "毛利一/毛利二瀑布桥、区域毛利与客户应收",
    procurement: "缺货/积压/临期预警、库存周转与采购单",
    fulfillment: "订/发/签四段履约、盘点差异与出入库流水",
    "expenses-roi": "费用结构、厂家返利台账与三单到账追踪",
    "data-ontology": "报表接入进度、异常挂起与补表指引",
  };

  const BIZ_TABLE_LABELS = {
    std_sales_orders: "销售订单",
    std_sales_order_lines: "销售商品明细",
    std_returns: "销退 / 售后单",
    std_return_lines: "销退商品明细",
    std_customers: "客户档案",
    std_products: "商品档案",
    std_warehouses: "仓库档案",
    std_assignments: "业务员片区管辖表",
    std_inventory_snapshots: "仓库库存快照",
    std_purchase_orders: "采购订单",
    std_purchase_order_lines: "采购商品明细",
    std_deliveries: "发货出库单",
    std_delivery_lines: "出库商品明细",
    std_stock_counts: "仓库盘点单",
    std_stock_count_lines: "盘点商品明细",
    std_inventory_moves: "库存出入库流水",
    fin_fee_ledger: "费用与厂家返利台账",
    std_ar_snapshots: "客户应收账款表",
    std_payments: "客户收款单",
    std_payment_allocations: "收款核销明细",
    std_settlements: "平台结算单",
    std_settlement_lines: "结算单明细",
    std_fee_items: "费用明细单",
    std_bank_receipts: "银行回单",
    std_policies: "返利与政策档案",
    ont_dimension_nodes: "区域 / 线路档案",
    ont_parties: "往来单位主档",
    ont_product_packs: "商品包装换算表",
    ont_product_source_maps: "跨系统货号对照表",
    kb_company_customer_facts: "客户现场经营记录",
    kb_customer_matters: "客户跟进事项",
    kb_fact_product_tags: "商品经营标签",
  };

  const BIZ_TABLE_SOURCE_HINT = {
    std_sales_orders: "让内勤从 ERP 导出「销售订单 / 销售明细」",
    std_sales_order_lines: "让内勤从 ERP 导出带商品行的「销售明细表」",
    std_returns: "让内勤或售后导出「销退单 / 售后退货表」",
    std_assignments: "让业务主管整理「业务员负责门店清单」",
    std_inventory_snapshots: "让库管导出当前「仓库库存查询表」",
    std_purchase_orders: "让采购导出「采购订单 / 采购入库单」",
    std_deliveries: "让库管或内勤导出「发货出库单」",
    std_stock_counts: "让库管导出「仓库盘点单」",
    std_inventory_moves: "让库管导出「库存调拨 / 出入库流水」",
    fin_fee_ledger: "让财务导出「费用与厂家返利台账」",
    std_ar_snapshots: "让财务导出「客户应收账款余额表」",
    std_settlements: "让财务导出「平台结算单与银行回单」",
    std_fee_items: "让财务导出「期间费用明细表」",
  };

  const BIZ_DIM_LABELS = {
    route: "业务区域 / 线路",
    brand: "品牌",
    category: "商品品类",
    channel: "销售渠道",
  };

  const BIZ_WF_LABELS = {
    "销退不计GP1口径调回": "销退调回",
    "缺成本销售收入剔除": "缺成本剔除",
    "已核成本销售收入": "已核收入",
    "毛利一(已核)": "已核毛利一",
    "净额毛利二": "扣费毛利二",
  };

  const BIZ_CARRIER_LABELS = {
    linked: "已关联出库",
    unlinked: "未关联订单",
    conflict: "口径冲突",
    delivery: "出库单",
    move: "库存流水",
    return: "退货回仓",
  };

  const BIZ_EVIDENCE_LABELS = {
    complete: "凭据齐全",
    partial: "凭据待补",
    missing: "缺凭据",
    pending: "待核",
  };

  const BIZ_CONCLUSION_LABELS = {
    PENDING_DECISION: "待您结合现场判断",
    INSUFFICIENT_EVIDENCE: "暂缺现场事实依据",
    EXPLAINED: "已有现场事实佐证",
  };

  const BIZ_MOVE_KIND_LABELS = {
    delivery: "发货出库",
    return: "退货入库",
    sale_out: "销售出库",
    return_in: "退货入仓",
    transfer: "仓间调拨",
    adjust: "盘点调整",
    purchase_in: "采购入库",
  };

  const BIZ_STAGE_LABELS = {
    L1: "基础经营",
    L2: "进阶仓配",
    L3: "财务利润",
  };

  const STOCK_STATUS_LABELS = {
    stockout_risk: "缺货风险",
    overstock_risk: "积压风险",
    near_expiry: "临期预警",
    expired_dead_stock: "已过期死货",
    healthy: "库存健康",
    no_sales: "缺日销依据",
    pending_available: "可售待核",
    pending: "待核",
  };

  const DETAIL_FIELD_LABELS = {
    doc_no: "单据编号",
    business_date: "业务日期",
    customer_name: "客户名称",
    route_name: "区域 / 线路",
    amount_label: "金额口径",
    amount_cents: "金额",
    returns_cents: "关联销退",
    net_amount_cents: "退后净额",
    amount_source: "金额来源",
    order_status: "订单状态",
    return_status: "退单状态",
    line_count: "商品明细行数",
    net_sales_status: "净销核算说明",
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function isSafeInternalPath(url) {
    if (!url || typeof url !== "string") return false;
    const trimmed = url.trim();
    if (!trimmed.startsWith("/") || trimmed.startsWith("//")) return false;
    if (trimmed.includes("\\") || /%5c/i.test(trimmed)) return false;
    try {
      const baseOrigin =
        global.location && global.location.origin && global.location.origin !== "null"
          ? global.location.origin
          : "http://localhost";
      const parsed = new URL(trimmed, baseOrigin);
      if (parsed.origin !== baseOrigin) return false;
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
      return parsed.pathname.startsWith("/");
    } catch (_e) {
      return false;
    }
  }

  function bizTabTitle(tabOrId) {
    const id = typeof tabOrId === "string" ? tabOrId : (tabOrId && tabOrId.id) || "";
    if (BIZ_TAB_TITLES[id]) return BIZ_TAB_TITLES[id];
    return typeof tabOrId === "object" && tabOrId && tabOrId.title ? String(tabOrId.title) : String(id);
  }

  function bizTableName(raw) {
    return BIZ_TABLE_LABELS[raw] || String(raw || "");
  }

  function bizSanitizeText(txt) {
    let out = String(txt || "");
    Object.keys(BIZ_TABLE_LABELS).forEach((k) => {
      if (out.includes(k)) out = out.split(k).join(BIZ_TABLE_LABELS[k]);
    });
    out = out
      .replace(/L1\s*[-–—~]\s*L3\s*/g, "")
      .replace(/\bL[123]\s+/g, "")
      .replace(/（?RLS\s*硬隔离）?/g, "")
      .replace(/业务员片区RLS/g, "业务员片区权限")
      .replace(/（严格仅计终端门店\s*customer_role='terminal'；/g, "（按当前客户台账统计；")
      .replace(/customer_role='terminal'/g, "当前客户台账")
      .replace(/仅统计\s*terminal\s*角色/g, "按当前客户台账统计")
      .replace(
        /本体覆盖度与数据契约地图（基于\s*core_v1\.yaml\s*动态推导\s*\+\s*一致性巡检）/g,
        "经营数据接入进度与账目核对巡检",
      );
    return out;
  }

  function fmtYuan(cents) {
    if (cents == null || cents === "" || Number.isNaN(Number(cents))) return "待核";
    const y = Number(cents) / 100;
    return "¥" + y.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtShortYuan(cents) {
    if (cents == null || cents === "" || Number.isNaN(Number(cents))) return "待核";
    const y = Number(cents) / 100;
    if (Math.abs(y) >= 100000000) return (y / 100000000).toFixed(2) + "亿";
    if (Math.abs(y) >= 10000) return (y / 10000).toFixed(1) + "万";
    return y.toFixed(0);
  }

  function fmtWan(cents) {
    if (cents == null || cents === "" || Number.isNaN(Number(cents))) return "待核";
    const y = Number(cents) / 100;
    if (Math.abs(y) >= 10000) return "¥" + (y / 10000).toFixed(2) + "万";
    return fmtYuan(cents);
  }

  function fmtPct(v) {
    if (v == null || v === "" || Number.isNaN(Number(v))) return "待核";
    return `${Number(v).toFixed(2)}%`;
  }

  function formatByUnit(val, unit, pending) {
    if (pending || val == null || val === "") return "待核";
    if (unit === "text") return String(val);
    const num = Number(val);
    if (Number.isNaN(num)) return String(val);
    if (unit === "cents") return fmtYuan(num);
    if (unit === "pct") return `${num.toFixed(1)}%`;
    if (unit === "days") return `${Math.round(num * 10) / 10} 天`;
    if (unit === "qty") return Number.isInteger(num) ? String(num) : num.toFixed(1);
    return Number.isInteger(num) ? num.toLocaleString("zh-CN") : num.toFixed(1);
  }

  function axisFormatterForUnit(unit) {
    if (unit === "cents") return (v) => fmtShortYuan(Number(v));
    if (unit === "pct") return (v) => `${Number(v).toFixed(0)}%`;
    if (unit === "days") return (v) => `${Math.round(Number(v))}天`;
    if (unit === "qty") return (v) => String(Math.round(Number(v) * 10) / 10);
    return (v) => String(Math.round(Number(v)));
  }

  function scoreColor(pct) {
    if (pct == null || Number.isNaN(Number(pct))) return "#8a93a3";
    const n = Number(pct);
    return n >= 80 ? "#1f9d55" : n >= 60 ? "#c99a06" : n >= 40 ? "#e8780c" : "#d9363e";
  }

  function marginColor(pct) {
    if (pct == null || Number.isNaN(Number(pct))) return "#8a93a3";
    const n = Number(pct);
    return n >= 20 ? "#1f9d55" : n >= 12 ? "#2f6fde" : n >= 5 ? "#c99a06" : "#d9363e";
  }

  function productDisplay(sku, productName) {
    const nm = String(productName || "").trim();
    const sk = String(sku || "").trim();
    return {
      title: nm || sk || "-",
      sub: nm && sk && nm !== sk ? `条码：${sk}` : "",
    };
  }

  // ── 轻提示 Toast ──
  let toastTimer = null;
  function showToast(msg, durationMs) {
    const box = document.getElementById("m-toast");
    if (!box) return;
    box.textContent = String(msg || "");
    box.classList.remove("hidden");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      box.classList.add("hidden");
    }, durationMs || 2200);
  }

  // ── 底部滑出抽屉（Bottom Sheet） ──
  let sheetSeq = 0;

  function openSheet(title, bodyNodeOrNodes, footNodeOrNodes) {
    sheetSeq += 1;
    const sheet = document.getElementById("m-sheet");
    const titleEl = document.getElementById("m-sheet-title");
    const bodyEl = document.getElementById("m-sheet-body");
    const footEl = document.getElementById("m-sheet-foot");
    if (!sheet || !titleEl || !bodyEl || !footEl) return sheetSeq;

    if (global.SMBMobileCharts && typeof global.SMBMobileCharts.disposeInside === "function") {
      global.SMBMobileCharts.disposeInside(bodyEl);
    }

    titleEl.textContent = String(title || "详情");
    bodyEl.replaceChildren();
    if (Array.isArray(bodyNodeOrNodes)) {
      bodyNodeOrNodes.forEach((n) => {
        if (n) bodyEl.appendChild(n);
      });
    } else if (bodyNodeOrNodes) {
      bodyEl.appendChild(bodyNodeOrNodes);
    }

    footEl.replaceChildren();
    if (Array.isArray(footNodeOrNodes) && footNodeOrNodes.length) {
      footNodeOrNodes.forEach((n) => {
        if (n) footEl.appendChild(n);
      });
      footEl.classList.remove("hidden");
    } else if (footNodeOrNodes && !Array.isArray(footNodeOrNodes)) {
      footEl.appendChild(footNodeOrNodes);
      footEl.classList.remove("hidden");
    } else {
      footEl.classList.add("hidden");
    }

    sheet.classList.remove("hidden");
    sheet.setAttribute("aria-hidden", "false");
    document.body.classList.add("sheet-open");
    bodyEl.scrollTop = 0;
    return sheetSeq;
  }

  function closeSheet() {
    sheetSeq += 1;
    const sheet = document.getElementById("m-sheet");
    const bodyEl = document.getElementById("m-sheet-body");
    const footEl = document.getElementById("m-sheet-foot");
    if (bodyEl && global.SMBMobileCharts && typeof global.SMBMobileCharts.disposeInside === "function") {
      global.SMBMobileCharts.disposeInside(bodyEl);
    }
    if (sheet) {
      sheet.classList.add("hidden");
      sheet.setAttribute("aria-hidden", "true");
    }
    if (bodyEl) bodyEl.replaceChildren();
    if (footEl) {
      footEl.replaceChildren();
      footEl.classList.add("hidden");
    }
    document.body.classList.remove("sheet-open");
  }

  function isSheetActive(token) {
    const sheet = document.getElementById("m-sheet");
    return Boolean(sheet && !sheet.classList.contains("hidden") && token === sheetSeq);
  }

  // ── 通用结构块 ──
  function makeSecTitle(title, metaText) {
    const row = el("div", "m-sec-title");
    const left = el("div", "m-sec-left");
    left.appendChild(el("span", "m-sec-bar"));
    left.appendChild(el("h2", "", title));
    row.appendChild(left);
    if (metaText) row.appendChild(el("span", "m-sec-meta", metaText));
    return row;
  }

  function makePill(text, tone) {
    return el("span", `m-pill ${tone || "p-n"}`, text);
  }

  function makeVerdict(label, text, tone, actionBtn) {
    const box = el("section", `m-verdict${tone ? ` tone-${tone}` : ""}`);
    const top = el("div", "m-verdict-top");
    const lblWrap = el("span", "m-verdict-lbl-wrap");
    lblWrap.appendChild(el("span", "m-verdict-dot"));
    lblWrap.appendChild(el("span", "m-verdict-lbl", label || "AI 经营晨报"));
    top.appendChild(lblWrap);
    if (actionBtn) top.appendChild(actionBtn);
    box.appendChild(top);
    box.appendChild(el("div", "m-verdict-tx", bizSanitizeText(text || "")));
    return box;
  }

  function makeKpiGrid(items) {
    const grid = el("div", "m-kpi-grid");
    (items || []).forEach((it) => {
      const tone = it.stripe || (it.valCls === "neg" ? "r" : it.valCls === "pos" ? "g" : it.valCls === "warn" ? "o" : "b");
      const box = el("div", `m-kpi tone-${tone}`);
      const head = el("div", "m-kpi-head");
      head.appendChild(el("div", "m-kpi-lbl", it.label || ""));
      head.appendChild(el("span", "m-kpi-dot"));
      box.appendChild(head);
      const valStr = String(it.value == null ? "待核" : it.value);
      const sizeCls = valStr.length >= 14 ? "val-tight" : valStr.length >= 11 ? "val-compact" : "";
      const valEl = el("div", `m-kpi-val ${sizeCls} ${it.valCls || ""}`.trim(), valStr);
      valEl.title = valStr;
      box.appendChild(valEl);
      if (it.sub) {
        box.appendChild(el("div", "m-kpi-sub", it.sub));
      }
      grid.appendChild(box);
    });
    return grid;
  }

  function makeCard(title, opts) {
    const o = opts || {};
    const card = el("section", "m-card");
    if (title || o.rightNode || o.sub) {
      const hd = el("div", "m-card-hd");
      const left = el("div", "m-card-hd-left");
      if (title) left.appendChild(el("h3", "", title));
      if (o.sub) left.appendChild(el("div", "m-card-sub", o.sub));
      hd.appendChild(left);
      if (o.rightNode) hd.appendChild(o.rightNode);
      card.appendChild(hd);
    }
    const body = el("div", "m-card-body");
    if (o.bodyNode) body.appendChild(o.bodyNode);
    card.appendChild(body);
    if (o.footText) {
      card.appendChild(el("div", "m-card-foot", o.footText));
    }
    return { card, body };
  }

  function makeDocLinkButton(docNo, detailUrl, prefix, opts) {
    if (!docNo || docNo === "-") return el("span", "", "-");
    if (!detailUrl) return el("span", "", String(docNo));
    const raw = String(docNo);
    const docRef = raw.includes(":") ? raw : `${prefix || "sales_order"}:${raw}`;
    const btn = el("button", "m-doc-link", raw);
    btn.type = "button";
    btn.dataset.docRef = docRef;
    if (isSafeInternalPath(detailUrl)) {
      btn.dataset.detailUrl = detailUrl;
    }
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      if (opts && opts.previewMode) {
        if (typeof opts.onPreviewBlock === "function") opts.onPreviewBlock(raw);
        else showToast(`预览态已锁定原单穿透（${raw}），上架后可查看原单`);
        return;
      }
      openDetailSheet(docRef, btn.dataset.detailUrl || "");
    });
    return btn;
  }

  function makeBizCard(spec) {
    const card = el("div", "m-biz-card");
    const top = el("div", "m-biz-top");
    const tw = el("div", "m-biz-title-wrap");
    tw.appendChild(el("div", "m-biz-title", spec.title || "-"));
    if (spec.sub) tw.appendChild(el("div", "m-biz-sub", spec.sub));
    top.appendChild(tw);
    if (spec.badge) {
      top.appendChild(makePill(spec.badge.text, spec.badge.cls));
    }
    card.appendChild(top);

    const metrics = spec.metrics || [];
    if (metrics.length) {
      const colsCls = metrics.length === 2 || metrics.length === 4 ? "cols-2" : "";
      const mg = el("div", `m-biz-metrics ${colsCls}`.trim());
      metrics.forEach((m) => {
        const cell = el("div", "m-biz-m");
        cell.appendChild(el("div", "m-biz-mk", m.k || ""));
        const vStr = String(m.v == null ? "待核" : m.v);
        const mv = el("div", `m-biz-mv ${m.cls || ""}`.trim(), vStr);
        mv.title = vStr;
        cell.appendChild(mv);
        mg.appendChild(cell);
      });
      card.appendChild(mg);
    }

    if (spec.footLeft || spec.footRight) {
      const foot = el("div", "m-biz-foot");
      if (spec.footLeft) {
        foot.appendChild(typeof spec.footLeft === "string" ? el("span", "", spec.footLeft) : spec.footLeft);
      } else {
        foot.appendChild(el("span", "", ""));
      }
      if (spec.footRight) {
        foot.appendChild(typeof spec.footRight === "string" ? el("span", "", spec.footRight) : spec.footRight);
      }
      card.appendChild(foot);
    }
    return card;
  }

  function makeExpandableList(items, renderItemFn, opts) {
    const o = opts || {};
    const list = Array.isArray(items) ? items : [];
    const defaultRows = Math.max(1, Number(o.defaultRows || 8));
    const wrap = el("div", "");
    if (!list.length) {
      wrap.appendChild(el("div", "m-empty", o.emptyText || "当前筛选下暂无数据"));
      return wrap;
    }

    let expanded = false;
    const listBox = el("div", "m-card-list");
    const btn = el("button", "m-expand-btn", "");
    btn.type = "button";

    function paint() {
      listBox.replaceChildren();
      const shown = expanded ? list : list.slice(0, defaultRows);
      shown.forEach((item, idx) => {
        const node = renderItemFn(item, idx);
        if (node) listBox.appendChild(node);
      });
      if (list.length > defaultRows) {
        const remain = list.length - defaultRows;
        btn.textContent = expanded
          ? `收起列表（仅看前 ${defaultRows} 条）`
          : `展开更多（还有 ${remain} 条 / 共 ${list.length} 条）`;
        btn.classList.remove("hidden");
      } else {
        btn.classList.add("hidden");
      }
    }

    btn.addEventListener("click", () => {
      expanded = !expanded;
      paint();
    });

    wrap.appendChild(listBox);
    wrap.appendChild(btn);
    paint();
    return wrap;
  }

  // ── WorkBuddy 2 步开通指引与复制指令（绝不提供网页上传 Excel）──
  function buildWorkBuddyPrompt(targetTitle, bizTables) {
    const uniqueTables = [];
    (bizTables || []).forEach((t) => {
      const s = String(t || "").trim();
      if (s && !uniqueTables.includes(s)) uniqueTables.push(s);
    });
    const tablePart = uniqueTables.length
      ? uniqueTables.join("、")
      : "对应未接入的 ERP 业务报表";
    return [
      `请帮我为啄客AI经营驾驶舱开通/补充「${targetTitle}」功能。`,
      `我已让同事从 ERP 导出了相关报表（${tablePart}），文件位置：我马上发给你或直接拖进对话框。`,
      "请严格按照项目内的《docs/WorkBuddy进场自动校正执行手册.md》执行：",
      "1. 先核对字段映射、金额单位（严禁把分与元混用）及退货/赠品口径，拿不准的先出选择题让我确认；",
      "2. 严禁直连或修改生产 ERP，先做只读预检（dry-run），确认无阻断错误后再安全入库；",
      "3. 如需按业务需要补充新报表或扩展视角，请在固定数据底座规范内按流程接入并核对行数；",
      "4. 全部导入校验完成后告诉我刷新经营驾驶舱，确认模块已自动点亮。",
    ].join("\n");
  }

  async function copyTextToClipboard(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (_e) {
        /* fallback below */
      }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "readonly");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_e) {
      ok = false;
    }
    document.body.removeChild(ta);
    return ok;
  }

  function openWorkBuddySheet(title, desc, rawTables) {
    const tables = (rawTables || []).filter(Boolean);
    const bizTables = [];
    tables.forEach((tb) => {
      const lbl = bizTableName(tb);
      if (!bizTables.includes(lbl)) bizTables.push(lbl);
    });
    const promptText = buildWorkBuddyPrompt(title, bizTables);

    const nodes = [];
    nodes.push(makeVerdict("模块用途", desc || "补齐对应报表后自动开通此经营视角。", "b"));

    const step1Card = makeCard("第 1 步：让同事从 ERP 导出对应报表", {
      sub: "放到本机同一个文件夹即可（无需网页上传）",
    });
    const ul = el("div", "m-kv-list");
    if (tables.length) {
      tables.forEach((tb) => {
        const row = el("div", "m-kv-row");
        row.appendChild(el("span", "m-kv-k", bizTableName(tb)));
        row.appendChild(el("span", "m-kv-v", BIZ_TABLE_SOURCE_HINT[tb] || "从 ERP 导出对应报表"));
        ul.appendChild(row);
      });
    } else {
      ul.appendChild(el("p", "", "按阶段让对应岗位从 ERP 导出缺失的业务报表。"));
    }
    step1Card.body.appendChild(ul);
    nodes.push(step1Card.card);

    const step2Card = makeCard("第 2 步：把表格交给你们的 WorkBuddy 自动补表", {
      sub: "严格按《docs/WorkBuddy进场自动校正执行手册.md》预检入库",
    });
    step2Card.body.appendChild(
      el(
        "p",
        "m-card-sub",
        `打开你们自己的 WorkBuddy 对话窗口，点击下方按钮复制现成指令并附上报表文件；导入完成后刷新本页，「${title}」就会自动点亮。`,
      ),
    );
    const pre = el("pre", "m-wb-pre", promptText);
    pre.style.marginTop = "8px";
    step2Card.body.appendChild(pre);
    nodes.push(step2Card.card);

    const copyBtn = makeIconBtn("m-btn m-btn-primary m-btn-full", "copy", "一键复制给 WorkBuddy", 15);
    copyBtn.id = "m-wb-copy-btn";
    copyBtn.addEventListener("click", async () => {
      const ok = await copyTextToClipboard(promptText);
      copyBtn.replaceChildren();
      if (ok) copyBtn.appendChild(makeIcon("check", 15));
      copyBtn.appendChild(el("span", "", ok ? "已复制，粘贴给 WorkBuddy" : "请长按上方指令手动复制"));
      showToast(ok ? "已复制 WorkBuddy 开通指令" : "当前浏览器限制自动复制，请长按指令复制");
      setTimeout(() => {
        if (copyBtn.isConnected) {
          copyBtn.replaceChildren(makeIcon("copy", 15), el("span", "", "一键复制给 WorkBuddy"));
        }
      }, 2500);
    });

    openSheet(`开通「${title}」`, nodes, [copyBtn]);
  }

  function openLockedTabGuide(tabOrId, extraAv) {
    const tabId = typeof tabOrId === "string" ? tabOrId : (tabOrId && tabOrId.id) || "";
    const title = bizTabTitle(tabOrId);
    const guideMap = {
      overview: {
        desc: "查看公司整体净销售、活跃终端、铺货率、区域分布与重点预警。",
        tables: ["std_sales_orders", "std_sales_order_lines", "std_customers", "std_products"],
      },
      weekly: {
        desc: "按自然周监控日均净销售、有单门店趋势与连续下滑预警。",
        tables: ["std_sales_orders", "std_sales_order_lines", "std_returns"],
      },
      operations: {
        desc: "监控门店开单率、生命周期分层、沉默/流失预警与复购超期提醒。",
        tables: ["std_sales_orders", "std_sales_order_lines", "std_customers"],
      },
      products: {
        desc: "核算热销品 ABC 结构、铺货率、未铺货机会门店与单品波动归因。",
        tables: ["std_sales_orders", "std_sales_order_lines", "std_products"],
      },
      fulfillment: {
        desc: "查看客户订货量、仓库实发量、客户签收量对照，以及各仓库盘点盈亏差异。",
        tables: ["std_deliveries", "std_stock_counts", "std_inventory_moves"],
      },
      "expenses-roi": {
        desc: "核算各品类/商品促销费用、厂家返利补偿与垫付、以及结算单到账核对。",
        tables: ["fin_fee_ledger", "std_fee_items", "std_settlements"],
      },
      efficiency: {
        desc: "核算每位业务员的管辖门店数、开单率、单店产值与新老店结构。",
        tables: ["std_assignments", "std_sales_orders", "std_sales_order_lines"],
      },
      finance: {
        desc: "核算公司毛利、费用后净毛利与客户应收账款余额。",
        tables: ["fin_fee_ledger", "std_ar_snapshots", "std_sales_order_lines"],
      },
      procurement: {
        desc: "监控各仓库缺货、积压、临期效期预警及采购进价波动。",
        tables: ["std_inventory_snapshots", "std_purchase_orders"],
      },
      "data-ontology": {
        desc: "检查各类 ERP 报表接入进度、异常挂起单据与维度归属完整度。",
        tables: ["std_sales_orders", "std_customers", "std_products"],
      },
    };
    const fallback = guideMap[tabId] || {
      desc: "补充对应业务台账后，该视角将自动开通并实时参与经营分析。",
      tables: ["std_sales_orders", "std_sales_order_lines"],
    };
    const dynTables =
      (extraAv && Array.isArray(extraAv.missing_tables) && extraAv.missing_tables.length
        ? extraAv.missing_tables
        : null) ||
      (typeof tabOrId === "object" &&
      tabOrId &&
      Array.isArray(tabOrId.missing_tables) &&
      tabOrId.missing_tables.length
        ? tabOrId.missing_tables
        : null);
    const dynHint =
      (extraAv && extraAv.unlock_hint) ||
      (typeof tabOrId === "object" && tabOrId && tabOrId.unlock_hint) ||
      "";
    openWorkBuddySheet(
      title,
      dynHint ? bizSanitizeText(dynHint) : fallback.desc,
      dynTables || fallback.tables,
    );
  }

  function makeMissBox(title, av) {
    const rawTables = (av && av.missing_tables) || [];
    const bizTables = [];
    const hints = [];
    rawTables.forEach((tb) => {
      const lbl = bizTableName(tb);
      if (!bizTables.includes(lbl)) bizTables.push(lbl);
      const h = BIZ_TABLE_SOURCE_HINT[tb];
      if (h && !hints.includes(h)) hints.push(h);
    });
    const rawDims = (av && av.missing_dimensions) || [];
    const bizDims = rawDims.map((d) => BIZ_DIM_LABELS[d] || d);

    const box = el("section", "m-miss-box");
    const h4 = el("h4");
    h4.appendChild(makeIcon("lock", 15));
    h4.appendChild(el("span", "", `暂未开通 · ${title}`));
    box.appendChild(h4);
    if (bizTables.length || bizDims.length) {
      const parts = [];
      if (bizTables.length) parts.push(`需补充报表：${bizTables.join("、")}`);
      if (bizDims.length) parts.push(`需补充维度：${bizDims.join("、")}`);
      box.appendChild(el("p", "", parts.join(" ｜ ")));
    }
    const hintText = hints.length
      ? `导出准备：${hints.slice(0, 3).join("；")}。`
      : bizSanitizeText((av && av.unlock_hint) || "补充对应业务报表导入后自动开通。");
    box.appendChild(el("p", "", hintText));
    box.appendChild(
      el("p", "", "本页不提供网页传表，请将导出表格交给你们自己的 WorkBuddy 按规范核对入库。"),
    );

    const btn = makeIconBtn("m-btn m-btn-ghost m-btn-sm", "copy", "查看 WorkBuddy 开通路径与指令", 14);
    btn.type = "button";
    btn.addEventListener("click", () => {
      openWorkBuddySheet(
        title,
        "由你们自己的 WorkBuddy 按项目规范校验表头、核对口径并安全导入后，对应视角自动点亮。",
        rawTables,
      );
    });
    box.appendChild(btn);
    return box;
  }

  // ── 鉴权原单明细抽屉（纯 DOM 零 innerHTML + 410 自动重签）──
  let detailLinkInFlight = false;

  async function openDetailSheet(docRef, initialUrl) {
    if (detailLinkInFlight) return;
    detailLinkInFlight = true;
    const API = global.SMBAPI;
    const token = openSheet(`原单明细 · ${docRef || ""}`, [
      el("div", "m-loading", "正在校验权限并读取原始单据…"),
    ]);
    try {
      let target = initialUrl && isSafeInternalPath(initialUrl) ? initialUrl : "";
      if (!target || target.startsWith("/api/workbench/detail-link")) {
        const issuer =
          target && target.startsWith("/api/workbench/detail-link")
            ? target
            : `/api/workbench/detail-link?doc_ref=${encodeURIComponent(docRef)}`;
        const issued = await API.get(issuer);
        target = issued.detail_url;
      }
      if (!isSafeInternalPath(target)) {
        throw new Error("非法的原单链接路径");
      }
      let resp = await fetch(target, { credentials: "same-origin" });
      if (resp.status === 410 && docRef) {
        const renewed = await API.get(
          `/api/workbench/detail-link?doc_ref=${encodeURIComponent(docRef)}`,
        );
        if (!isSafeInternalPath(renewed.detail_url)) {
          throw new Error("非法的原单重签路径");
        }
        resp = await fetch(renewed.detail_url, { credentials: "same-origin" });
      }
      const payload = await resp.json().catch(() => ({ detail: `HTTP ${resp.status}` }));
      if (!isSheetActive(token)) return;
      if (!resp.ok) {
        const errBox = el("div", "m-status-box err", String(payload.detail || `HTTP ${resp.status}`));
        openSheet("原单明细读取受限", [errBox]);
        return;
      }

      const nodes = [];
      const topRow = el("div", "m-chip-wrap");
      topRow.appendChild(makePill(payload.source || "企业数据", "p-b"));
      topRow.appendChild(makePill("一次性鉴权短链已核验", "p-g"));
      nodes.push(topRow);

      const det = payload.detail || {};
      const kv = el("div", "m-kv-list");
      const shownKeys = new Set();
      Object.entries(DETAIL_FIELD_LABELS).forEach(([k, lbl]) => {
        if (det[k] === undefined || det[k] === null) return;
        if (k === "returns_cents" && Number(det[k]) === 0) return;
        shownKeys.add(k);
        const row = el("div", "m-kv-row");
        row.appendChild(el("span", "m-kv-k", lbl));
        const val =
          k === "amount_cents" || k === "returns_cents" || k === "net_amount_cents"
            ? fmtYuan(det[k])
            : String(det[k]);
        row.appendChild(el("span", "m-kv-v", val));
        kv.appendChild(row);
      });
      if (kv.childNodes.length) {
        const c = makeCard("电子小票摘要", { bodyNode: kv });
        nodes.push(c.card);
      }

      if (Array.isArray(det.lines) && det.lines.length) {
        shownKeys.add("lines");
        shownKeys.add("lines_truncated");
        const lineWrap = el("div", "m-card-list");
        det.lines.forEach((ln) => {
          lineWrap.appendChild(
            makeBizCard({
              title: ln.product_name || ln.sku || "-",
              sub: `${ln.trade_qty} ${ln.trade_unit || ""} × ${fmtYuan(ln.trade_unit_price_cents)}`,
              badge: ln.is_free_gift
                ? { text: "赠品", cls: "p-b" }
                : { text: fmtYuan(ln.line_amount_cents), cls: "p-g" },
            }),
          );
        });
        nodes.push(makeCard(`商品明细（${det.lines.length} 行）`, { bodyNode: lineWrap }).card);
      }

      const extraKeys = Object.keys(det).filter((k) => !shownKeys.has(k));
      if (extraKeys.length && !kv.childNodes.length) {
        const rawPre = el("pre", "m-wb-pre", JSON.stringify(det, null, 2));
        const rawCard = makeCard("完整鉴权载荷", { bodyNode: rawPre });
        nodes.push(rawCard.card);
      }
      openSheet(`原单明细 · ${payload.doc || docRef || ""}`, nodes);
    } catch (err) {
      if (!isSheetActive(token)) return;
      openSheet("原单明细读取受限", [
        el("div", "m-status-box err", err && err.message ? err.message : String(err)),
      ]);
    } finally {
      detailLinkInFlight = false;
    }
  }

  function formatInclusivePeriodPair(pair, endInclusive) {
    if (!Array.isArray(pair) || pair.length < 2) return "";
    const s = String(pair[0] || "");
    if (endInclusive) return `${s}~${endInclusive}`;
    const e = String(pair[1] || "");
    if (e > s) {
      const d = new Date(`${e}T00:00:00Z`);
      if (!Number.isNaN(d.getTime())) {
        d.setUTCDate(d.getUTCDate() - 1);
        return `${s}~${d.toISOString().slice(0, 10)}`;
      }
    }
    return `${s}~${e}`;
  }

  // ── 经营波动归因抽屉（纯 DOM）──
  async function openAttributionSheet(filters, sku, productName) {
    const API = global.SMBAPI;
    const dispTitle = productName || sku;
    const title = dispTitle ? `波动归因 · ${dispTitle}` : "经营波动归因";
    const token = openSheet(title, [el("div", "m-loading", "正在对比期次并检索已核现场事实…")]);
    try {
      const q = Object.assign({}, filters || {});
      if (sku) q.sku = sku;
      const res = await API.get("/api/workbench/attribution", q);
      if (!isSheetActive(token)) return;

      const storeLabel = res.store_name ? String(res.store_name) : "";
      const resolvedTitle =
        dispTitle && storeLabel
          ? `波动归因 · ${storeLabel} · ${dispTitle}`
          : dispTitle
            ? `波动归因 · ${dispTitle}`
            : storeLabel
              ? `门店波动归因 · ${storeLabel}`
              : title;
      const sheetTitleNode = document.getElementById("m-sheet-title");
      if (sheetTitleNode) {
        sheetTitleNode.textContent = resolvedTitle;
      }

      const badgeCls =
        res.conclusion === "PENDING_DECISION"
          ? "p-b"
          : res.conclusion === "INSUFFICIENT_EVIDENCE"
            ? "p-o"
            : "p-g";
      const conclText = BIZ_CONCLUSION_LABELS[res.conclusion] || String(res.conclusion || "");

      const nodes = [];
      nodes.push(
        makeVerdict("归因判定", res.summary_text || "", "b", makePill(conclText, badgeCls)),
      );

      const delta = res.delta_cents == null ? null : Number(res.delta_cents);
      nodes.push(
        makeKpiGrid([
          {
            label: "本期净销售",
            value: fmtYuan(res.current_cents),
            sub: formatInclusivePeriodPair(res.current_period, res.current_end_inclusive),
            stripe: "b",
          },
          {
            label: "基期净销售",
            value: fmtYuan(res.baseline_cents),
            sub: formatInclusivePeriodPair(res.baseline_period, res.baseline_end_inclusive),
            stripe: "n",
          },
          {
            label: "变动额",
            value: fmtYuan(res.delta_cents),
            sub:
              res.change_pct != null
                ? `变动幅度 ${res.change_pct}%`
                : res.delta_cents == null
                  ? "口径待核"
                  : "基期为 0",
            valCls: delta == null ? "" : delta < 0 ? "neg" : "pos",
            stripe: delta == null ? "w" : delta < 0 ? "r" : "g",
          },
          {
            label: "已核业务事实",
            value: `${(res.verified_facts || []).length} 条`,
            sub: "仅展示有现场记录依据的条目",
            stripe: "g",
          },
        ]),
      );

      const facts = res.verified_facts || [];
      const factBody = el("div", "m-card-list");
      if (facts.length) {
        facts.forEach((f) => {
          const linksWrap = el("div", "m-chip-wrap");
          (f.order_links || []).forEach((lk) => {
            linksWrap.appendChild(
              makeDocLinkButton(lk.doc_no || lk.ref, lk.detail_url, "sales_order"),
            );
          });
          factBody.appendChild(
            makeBizCard({
              title: f.customer_name || "客户记录",
              sub: f.fact_text || "",
              badge: { text: f.fact_kind || "已核事实", cls: "p-g" },
              footLeft: linksWrap.childNodes.length ? linksWrap : "无关联原单",
            }),
          );
        });
      } else {
        factBody.appendChild(el("div", "m-empty", "暂无已确认的客户或商品现场记录。"));
      }
      nodes.push(makeCard("已核实业务事实", { bodyNode: factBody }).card);

      const causes = res.unverified_causes || [];
      if (causes.length) {
        const cList = el("div", "m-kv-list");
        causes.forEach((c, idx) => {
          const row = el("div", "m-kv-row");
          row.appendChild(el("span", "m-kv-k", `${idx + 1}.`));
          row.appendChild(el("span", "m-kv-v", bizSanitizeText(c)));
          cList.appendChild(row);
        });
        nodes.push(makeCard("待进一步核实的原因", { bodyNode: cList }).card);
      }

      openSheet(resolvedTitle, nodes);
    } catch (err) {
      if (!isSheetActive(token)) return;
      openSheet("归因加载失败", [
        el("div", "m-status-box err", err && err.message ? err.message : String(err)),
      ]);
    }
  }

  global.SMBMobileUI = {
    ROLE_LABELS,
    TAB_ICONS,
    BIZ_TAB_TITLES,
    BIZ_TAB_DESCS,
    BIZ_TABLE_LABELS,
    BIZ_TABLE_SOURCE_HINT,
    BIZ_DIM_LABELS,
    BIZ_WF_LABELS,
    BIZ_CARRIER_LABELS,
    BIZ_EVIDENCE_LABELS,
    BIZ_CONCLUSION_LABELS,
    BIZ_MOVE_KIND_LABELS,
    BIZ_STAGE_LABELS,
    STOCK_STATUS_LABELS,
    el,
    makeIcon,
    makeIconBtn,
    isSafeInternalPath,
    bizTabTitle,
    bizTableName,
    bizSanitizeText,
    fmtYuan,
    fmtShortYuan,
    fmtWan,
    fmtPct,
    formatByUnit,
    axisFormatterForUnit,
    scoreColor,
    marginColor,
    productDisplay,
    showToast,
    openSheet,
    closeSheet,
    isSheetActive,
    makeSecTitle,
    makePill,
    makeVerdict,
    makeKpiGrid,
    makeCard,
    makeDocLinkButton,
    makeBizCard,
    makeExpandableList,
    buildWorkBuddyPrompt,
    copyTextToClipboard,
    openWorkBuddySheet,
    openLockedTabGuide,
    makeMissBox,
    openDetailSheet,
    openAttributionSheet,
  };
})(window);
