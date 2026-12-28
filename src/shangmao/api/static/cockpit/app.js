/* 商贸Bot 经营驾驶舱前端主控制器 */
(function (global) {
  "use strict";

  const C = global.SMBCharts;
  const API = global.SMBAPI;

  function svgIc(inner, size) {
    const s = size || 15;
    return `<svg viewBox="0 0 24 24" width="${s}" height="${s}" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;
  }

  const ICON_MOON = svgIc('<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>', 13.5);
  const ICON_SUN = svgIc('<circle cx="12" cy="12" r="4.2"/><line x1="12" y1="2.5" x2="12" y2="4.5"/><line x1="12" y1="19.5" x2="12" y2="21.5"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="2.5" y1="12" x2="4.5" y2="12"/><line x1="19.5" y1="12" x2="21.5" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/>', 13.5);
  const ICON_SPARK = svgIc('<path d="M12 3l1.6 4.8L18.5 9.5l-4.9 1.7L12 16l-1.6-4.8L5.5 9.5l4.9-1.7L12 3z"/>', 13);
  const ICON_ACTIVITY = svgIc('<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>', 13.5);
  const ICON_BELL = svgIc('<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/>', 13.5);

  const TAB_ICONS = {
    overview: svgIc('<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/>'),
    "target-profit": svgIc('<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1.5"/>'),
    alerts: svgIc('<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/>'),
    weekly: svgIc('<rect x="3" y="4" width="18" height="17" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/>'),
    operations: svgIc('<path d="M3 9l2-5h14l2 5"/><path d="M3 9a3 3 0 0 0 6 0 3 3 0 0 0 6 0 3 3 0 0 0 6 0"/><path d="M5 12v8h14v-8"/>'),
    products: svgIc('<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/>'),
    efficiency: svgIc('<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>'),
    "data-ontology": svgIc('<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>'),
    finance: svgIc('<rect x="2" y="5" width="20" height="14" rx="2"/><line x1="2" y1="10" x2="22" y2="10"/><line x1="6" y1="15" x2="10" y2="15"/>'),
    procurement: svgIc('<path d="M6 2L3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"/><line x1="3" y1="6" x2="21" y2="6"/><path d="M16 10a4 4 0 0 1-8 0"/>'),
    fulfillment: svgIc('<rect x="1" y="3" width="15" height="13" rx="1"/><polygon points="16 8 20 8 23 11 23 16 16 16 16 8"/><circle cx="5.5" cy="18.5" r="2.5"/><circle cx="18.5" cy="18.5" r="2.5"/>'),
    "expenses-roi": svgIc('<polyline points="23 6 13.5 15.5 8.5 10.5 1 18"/><polyline points="17 6 23 6 23 12"/>'),
    "distill-insights": svgIc('<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/><circle cx="17.5" cy="6.5" r="3.5"/><path d="M6.5 14v7"/><path d="M3 17.5h7"/>'),
  };

  const BIZ_TAB_TITLES = {
    overview: "总览",
    "target-profit": "目标与毛利",
    alerts: "经营预警",
    weekly: "周度",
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
    std_ap_snapshots: "供应商应付到期表",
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
    std_ap_snapshots: "让财务导出「供应商应付账款/到期表」",
    std_settlements: "让财务导出「平台结算单与银行回单」",
    std_fee_items: "让财务导出「期间费用明细表」",
  };

  const BIZ_DIM_LABELS = {
    route: "配送线路",
    sales_region: "片区与配送线路",
    brand: "品牌",
    category: "商品品类",
    channel: "销售渠道",
  };

  const BIZ_WF_LABELS = {
    "销退不计GP1口径调回": "销退口径调回",
    "缺成本销售收入剔除": "缺成本收入剔除",
    "已核成本销售收入": "已核成本收入",
    "毛利一(已核)": "已核毛利一",
    "净额毛利二": "扣费后毛利二",
  };

  const BIZ_CARRIER_LABELS = {
    fk: "原单直连",
    key: "主键匹配",
    rule: "规则匹配",
    fuzzy: "智能匹配",
    manual: "人工核对",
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
    delivery_line: "发货出库",
    return: "退货入库",
    return_line: "销退回仓",
    sale_out: "销售出库",
    return_in: "退货入仓",
    transfer: "仓间调拨",
    adjust: "盘点调整",
    opening: "期初结存",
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

  const TAB_GROUPS = [
    { label: "经营总览", ids: ["overview", "target-profit", "alerts", "weekly"] },
    { label: "业务分析", ids: ["operations", "products", "distill-insights", "efficiency"] },
    { label: "财务与供应链", ids: ["finance", "procurement", "fulfillment", "expenses-roi"] },
    { label: "数据与底座", ids: ["data-ontology"] },
  ];

  const DEMO_ROLES = {
    boss: {
      name: "老板全局",
      short: "老板",
      avatar: "总",
      scope: "全盘经营与风控 · 演示切换",
      greeting: "老板",
      focusTabs: ["overview", "alerts", "finance"],
      focusHint: "聚焦全盘毛利、现金回款、高危预警与行动闭环",
    },
    ops: {
      name: "运营经理",
      short: "运营",
      avatar: "运",
      scope: "门店动销与人效 · 演示切换",
      greeting: "运营经理",
      focusTabs: ["operations", "products", "distill-insights", "efficiency", "alerts"],
      focusHint: "优先盯防大户掉单、终端铺货缺口与业务员开单率",
    },
    finance: {
      name: "财务主管",
      short: "财务",
      avatar: "财",
      scope: "毛利应收与费用 · 演示切换",
      greeting: "财务主管",
      focusTabs: ["finance", "expenses-roi", "alerts"],
      focusHint: "优先核查价格倒挂亏损、客户应收敞口与返利核销",
    },
    scm: {
      name: "仓配采购",
      short: "仓配",
      avatar: "仓",
      scope: "库存临期与履约 · 演示切换",
      greeting: "仓配负责人",
      focusTabs: ["procurement", "fulfillment", "alerts"],
      focusHint: "优先处理临期滞销抢救、缺货补采与出库签收差异",
    },
  };

  const state = {
    boot: null,
    activeTab: "overview",
    theme: "light",
    timePreset: "default",
    demoRole: "boss",
    ovAlertSev: "all",
    opsWarnFilter: "all",
    opsRegionFilter: "all",
    opsQuadFilter: "all",
    opsStoreSearch: "",
    opsShowAllStores: false,
    prodAbcFilter: "all",
    prodCatFilter: "all",
    procStatusFilter: "all",
    procWhFilter: "all",
    effPaceFilter: "all",
    showZeroSkus: false,
    showAllReps: false,
    alertRadarData: null,
    alertRadarCount: null,
    alertRadarCategory: "all",
    alertRadarView: "active",
    v2TodayActions: null,
    lastTabPayload: null,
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

  const $ = (id) => document.getElementById(id);

  function esc(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function bizTabTitle(tabOrId) {
    const id = typeof tabOrId === "string" ? tabOrId : (tabOrId && tabOrId.id) || "";
    if (BIZ_TAB_TITLES[id]) return BIZ_TAB_TITLES[id];
    return typeof tabOrId === "object" && tabOrId && tabOrId.title ? tabOrId.title : id;
  }

  function bizTableName(raw) {
    return BIZ_TABLE_LABELS[raw] || raw;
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
      .replace(/单事实域\s*sales_and_returns/g, "销售与销退统一口径")
      .replace(/\bsales_and_returns\b/g, "销售与销退台账")
      .replace(/^原语\s+/g, "")
      .replace(/（严格仅计终端门店\s*customer_role='terminal'；/g, "（按当前客户台账统计；")
      .replace(/customer_role='terminal'/g, "当前客户台账")
      .replace(/仅统计\s*terminal\s*角色/g, "按当前客户台账统计")
      .replace(/本体覆盖度与数据契约地图（基于\s*core_v1\.yaml\s*动态推导\s*\+\s*一致性巡检）/g, "经营数据接入进度与账目核对巡检");
    return out;
  }

  function skuCellHtml(sku, productName, cellCls) {
    const nm = String(productName || "").trim();
    const sk = String(sku || "").trim();
    const main = nm || sk || "-";
    const tip = nm && sk && nm !== sk ? `${nm}（条码：${sk}）` : main;
    const sub = nm && sk && nm !== sk ? `<span class="sku-sub">${esc(sk)}</span>` : "";
    return `<td class="${cellCls || "cell-clip"}" title="${esc(tip)}"><span class="sku-main">${esc(main)}</span>${sub}</td>`;
  }

  function clipCell(text, cls, titleText) {
    const s = String(text == null || text === "" ? "-" : text);
    return `<td class="${cls || "cell-clip"}" title="${esc(titleText || s)}">${esc(s)}</td>`;
  }

  function fmtPct(v) {
    return v == null || Number.isNaN(Number(v)) ? "待核" : Number(v).toFixed(2) + "%";
  }

  function fmtPct1(v) {
    return v == null || Number.isNaN(Number(v)) ? "待核" : Number(v).toFixed(1) + "%";
  }

  function fmtYuanOrPending(v) {
    return v == null || Number.isNaN(Number(v)) ? "待核" : C.fmtYuan(v);
  }

  function compactMoneyParts(cents) {
    if (cents == null || Number.isNaN(Number(cents))) {
      return { main: "待核", unit: "", exact: "待核（缺依据）", text: "待核" };
    }
    if (C && typeof C.fmtCompactMoney === "function") {
      return C.fmtCompactMoney(Number(cents));
    }
    const y = Number(cents) / 100;
    const exact = C.fmtYuan(cents);
    if (Math.abs(y) >= 100000000) {
      const m = (y / 100000000).toFixed(2);
      return { main: m, unit: "亿", exact, text: `${m}亿` };
    }
    if (Math.abs(y) >= 10000) {
      const m = (y / 10000).toFixed(2);
      return { main: m, unit: "万", exact, text: `${m}万` };
    }
    return { main: exact, unit: "", exact, text: exact };
  }

  function distributionGrade(pct) {
    if (pct == null) return { label: "铺货待核", cls: "p-n" };
    if (pct >= 80) return { label: "铺货优秀", cls: "p-g" };
    if (pct >= 65) return { label: "铺货良好", cls: "p-b" };
    return { label: "待拓展", cls: "p-o" };
  }

  function riskBreakdown(sum) {
    return [
      ["毛利蚀损", sum.profit_loss_impact_cents],
      ["库存货值", sum.inventory_value_impact_cents],
      ["人员销售下滑", sum.sales_drop_impact_cents],
      ["预计月毛利流失", sum.estimated_profit_impact_cents],
      ["预计月销流失", sum.estimated_sales_impact_cents],
    ].filter(([, value]) => value > 0).map(([label, value]) => label + " " + fmtMoneyText(value));
  }

  function fmtMoneyText(cents) {
    return compactMoneyParts(cents).text;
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

  function sec(_layer, title, subText) {
    return `<div class="sec-t"><span>${esc(title)}</span>${subText ? `<span class="sec-sub">${esc(subText)}</span>` : ""}</div>`;
  }

  function kpiGridClass(count) {
    if (count === 6) return "g3";
    if (count === 5) return "g5";
    if (count === 3) return "g3";
    if (count === 2) return "g2";
    return "g4";
  }

  function kpiBox(label, value, sub, valCls, stripeCls, opt) {
    const o = opt || {};
    const tone =
      stripeCls ||
      (valCls === "neg" ? "r" : valCls === "pos" ? "g" : valCls === "warn" ? "o" : "b");
    const badgeHtml = o.badgeText
      ? `<span class="pill ${esc(o.badgeCls || "p-n")}">${esc(o.badgeText)}</span>`
      : "";
    const valInner = o.rawValHtml != null ? o.rawValHtml : esc(value);
    const titleAttr = o.exactTitle ? ` title="${esc(o.exactTitle)}"` : "";
    const extraCls = o.activeFilter ? " is-active-filter" : "";
    const clickAttrs = o.clickAttrs ? ` ${o.clickAttrs}` : "";
    return `<div class="kpi ${esc(tone)}${extraCls}"${clickAttrs}><div class="kpi-top"><div class="lbl"><span class="kpi-dot"></span>${esc(label)}</div>${badgeHtml}</div><div class="val ${esc(valCls || "")}"${titleAttr}>${valInner}</div>${sub ? `<div class="sub" title="${esc(sub)}">${esc(sub)}</div>` : ""}</div>`;
  }

  function arKpiBox(k, paymentHint = "") {
    const sub = (k.ar_scope_note || `快照日 ${k.ar_snapshot_date || "—"}`) + paymentHint;
    const options = { badgeText: k.ar_balance_cents == null ? "待核" : "应收敞口", badgeCls: "p-o" };
    if (k.ar_balance_cents == null) {
      return kpiBox("最新应收余额", "待核", sub, "", "o", options);
    }
    return moneyKpiBox("最新应收余额", k.ar_balance_cents, sub, "", "o", options);
  }

  function moneyKpiBox(label, cents, sub, valCls, stripeCls, opt) {
    const cm = compactMoneyParts(cents);
    const rawValHtml = cm.unit
      ? `${esc(cm.main)}<span class="unit">${esc(cm.unit)}</span>`
      : esc(cm.main);
    const exactTitle = cents != null && !Number.isNaN(Number(cents)) ? `精确原值：${cm.exact}` : cm.exact;
    return kpiBox(
      label,
      cm.text,
      sub,
      valCls,
      stripeCls,
      Object.assign({}, opt || {}, { rawValHtml, exactTitle }),
    );
  }

  function card(title, body, rightMeta, foot, soHtml) {
    return `<div class="card"><div class="card-hd"><h3>${esc(title)}</h3>${rightMeta ? `<small>${esc(rightMeta)}</small>` : ""}</div>${body}${soHtml ? `<div class="so">${soHtml}</div>` : ""}${foot ? `<div class="card-foot">${foot}</div>` : ""}</div>`;
  }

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
        /* fall through to legacy copy */
      }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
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

  function missBox(title, av) {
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
    const needStr = [...bizTables, ...bizDims].slice(0, 3).join("、");
    return `
      <div class="miss-box">
        <div class="wb-inline-bar" style="margin-top:0">
          <span><b>未接入 · ${esc(title)}</b>${needStr ? ` <span class="sub">（缺 ${esc(needStr)}）</span>` : ""}</span>
          <button type="button" class="btn-ghost btn-sm" data-wb-open-guide="1" data-wb-title="${esc(title)}" data-wb-tables="${esc(rawTables.join(","))}">如何接入</button>
        </div>
      </div>
    `;
  }

  function openWorkBuddyGuide(title, desc, rawTables) {
    const tables = (rawTables || []).filter(Boolean);
    const bizTables = [];
    tables.forEach((tb) => {
      const lbl = bizTableName(tb);
      if (!bizTables.includes(lbl)) bizTables.push(lbl);
    });
    const stepsHtml = tables.length
      ? tables
          .map(
            (tb) =>
              `<li><b>${esc(bizTableName(tb))}</b>：${esc(BIZ_TABLE_SOURCE_HINT[tb] || "从 ERP 导出对应报表")}</li>`,
          )
          .join("")
      : "<li>按阶段让对应岗位从 ERP 导出缺失的业务报表。</li>";
    const promptText = buildWorkBuddyPrompt(title, bizTables);
    openDrawer(
      `如何通过 WorkBuddy 开通「${title}」`,
      `
        <div class="verdict"><div class="verdict-body"><div class="lb">模块用途</div><div class="tx">${esc(desc)}</div></div></div>
        <div class="card" style="margin-top:12px">
          <div class="card-hd"><h3>第 1 步：找对应岗位导出报表</h3><small>放到本机同一个文件夹即可</small></div>
          <ul style="padding-left:18px;line-height:2;font-size:13.5px">${stepsHtml}</ul>
        </div>
        <div class="card" style="margin-top:12px">
          <div class="card-hd"><h3>第 2 步：把表格交给你们的 WorkBuddy 自动导入</h3><small>不走网页上传，安全核对口径</small></div>
          <ol class="wb-steps">
            <li>打开你们自己的 <b>WorkBuddy</b> 对话窗口；</li>
            <li>点下方按钮复制规范指令并粘贴发送，同时把第 1 步导出的表格文件（或文件夹路径）发给 WorkBuddy；</li>
            <li>WorkBuddy 会按《<code>docs/WorkBuddy进场自动校正执行手册.md</code>》先核对口径并预检，确认无误后自动导入，完成后刷新本页面，<b>「${esc(title)}」</b>就会自动点亮。</li>
          </ol>
          <div class="wb-prompt-card">
            <div class="wb-prompt-hd">
              <strong>发给 WorkBuddy 的现成指令（可直接复制）</strong>
              <button type="button" class="btn-primary btn-sm" data-wb-copy="1">📋 一键复制给 WorkBuddy</button>
            </div>
            <pre class="wb-prompt-pre">${esc(promptText)}</pre>
          </div>
        </div>
      `,
    );
  }

  function openLockedTabGuide(tabObj) {
    const title = bizTabTitle(tabObj);
    const guideMap = {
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
        tables: ["std_assignments"],
      },
      finance: {
        desc: "核算公司毛利、费用后净毛利与客户应收账款余额。",
        tables: ["fin_fee_ledger", "std_ar_snapshots"],
      },
      procurement: {
        desc: "监控各仓库缺货、积压、临期效期预警及采购进价波动。",
        tables: ["std_inventory_snapshots", "std_purchase_orders"],
      },
    };
    const g = guideMap[tabObj.id] || {
      desc: "补充对应业务台账后，该视角将自动开通并实时参与经营分析。",
      tables: [],
    };
    openWorkBuddyGuide(title, g.desc, g.tables);
  }

  function docLinkHtml(docNo, detailUrl, prefix) {
    if (!docNo || docNo === "-") return "-";
    if (!detailUrl) return esc(docNo);
    const raw = String(docNo);
    const docRef = raw.includes(":") ? raw : `${prefix || "sales_order"}:${raw}`;
    return `<a class="doc-link" href="${esc(detailUrl)}" data-doc-ref="${esc(docRef)}">${esc(docNo)}</a>`;
  }

  let activeDrawerSessionSeq = 0;

  function openDrawer(title, html) {
    const seq = (openDrawer._sessionSeq = (openDrawer._sessionSeq || 0) + 1);
    activeDrawerSessionSeq = seq;
    const bodyEl = $("drawer-body");
    if (bodyEl) {
      delete bodyEl.dataset.builderToken;
      if (C && typeof C.disposeInside === "function") C.disposeInside(bodyEl);
    }
    const panel = document.querySelector("#ck-drawer .drawer-panel");
    if (panel) panel.classList.remove("wide");
    $("drawer-title").textContent = title;
    $("drawer-body").innerHTML = html;
    $("ck-drawer").classList.remove("hidden");
    $("ck-drawer").setAttribute("aria-hidden", "false");
    return seq;
  }

  function closeDrawer() {
    activeDrawerSessionSeq = openDrawer._sessionSeq = (openDrawer._sessionSeq || 0) + 1;
    const bodyEl = $("drawer-body");
    if (bodyEl) {
      delete bodyEl.dataset.builderToken;
      if (C && typeof C.disposeInside === "function") C.disposeInside(bodyEl);
    }
    const panel = document.querySelector("#ck-drawer .drawer-panel");
    if (panel) panel.classList.remove("wide");
    $("ck-drawer").classList.add("hidden");
    $("ck-drawer").setAttribute("aria-hidden", "true");
  }

  function openDetailLinkGuarded(docRef, href) {
    const detailToken = openDrawer(
      "原单明细核验中",
      '<div class="loading-box">正在校验权限并读取原始单据…</div>',
    );
    return API.openDetailLink(docRef, href, (title, html) => {
      if (detailToken !== activeDrawerSessionSeq) return;
      const dr = $("ck-drawer");
      if (dr && dr.classList && dr.classList.contains("hidden")) return;
      openDrawer(title, html);
    });
  }

  async function refreshCustomModules(focusSlug, switchToFocus) {
    try {
      const resp = await API.get("/api/workbench/modules");
      if (state.boot) {
        state.boot.custom_modules = resp.modules || [];
        if (resp.capabilities) state.boot.module_caps = resp.capabilities;
      }
      if (switchToFocus && focusSlug) {
        state.activeTab = `m:${focusSlug}`;
      } else if (state.activeTab.startsWith("m:")) {
        const curSlug = state.activeTab.slice(2);
        const stillThere = ((state.boot && state.boot.custom_modules) || []).some(
          (m) => m.slug === curSlug,
        );
        if (!stillThere) state.activeTab = "overview";
      }
      renderNav();
      if (switchToFocus || state.activeTab.startsWith("m:") || state.activeTab === "overview") {
        loadActiveTab();
      }
    } catch (_err) {
      renderNav();
    }
  }

  function openModuleBuilder(editSlug, initialTab) {
    if (!global.SMBModuleBuilder) return;
    const caps = (state.boot && state.boot.module_caps) || {};
    global.SMBModuleBuilder.openBuilder({
      editSlug: editSlug || null,
      initialTab: initialTab || "compose",
      canPublish: Boolean(caps.can_publish),
      filters: state.filters,
      closeDrawer,
      onOpenModule: (slug) => {
        state.activeTab = `m:${slug}`;
        renderNav();
        loadActiveTab();
      },
      onModulesChanged: (slug, autoSwitch) => refreshCustomModules(slug, autoSwitch),
    });
  }

  function goTab(tabId) {
    if (!state.boot) return;
    if (tabId === "alerts") {
      state.activeTab = "alerts";
      renderNav();
      loadActiveTab();
      if (typeof global.scrollTo === "function") global.scrollTo({ top: 0, behavior: "smooth" });
      return;
    }
    const hit = (state.boot.tabs || []).find((t) => t.id === tabId);
    if (!hit) return;
    if (hit.status === "locked") {
      openLockedTabGuide(hit);
      return;
    }
    state.activeTab = tabId;
    renderNav();
    loadActiveTab();
    if (typeof global.scrollTo === "function") global.scrollTo({ top: 0, behavior: "smooth" });
  }

  function isDemoContext() {
    if (global.__SMB_OFFLINE_STANDALONE__) return true;
    if (state.boot && typeof state.boot.is_demo === "boolean") return state.boot.is_demo;
    return Boolean(API && API.isDemoQuery);
  }

  function getActiveRoleCfg() {
    return DEMO_ROLES[state.demoRole] || DEMO_ROLES.boss;
  }

  function applyTheme(nextTheme, rerender) {
    const t = nextTheme === "dark" ? "dark" : "light";
    state.theme = t;
    if (document.documentElement && typeof document.documentElement.setAttribute === "function") {
      document.documentElement.setAttribute("data-theme", t);
    }
    try {
      if (typeof global.localStorage !== "undefined" && global.localStorage) {
        global.localStorage.setItem("smb_cockpit_theme", t);
      }
    } catch (_e) {
      /* ignore */
    }
    const btn = $("btn-theme-toggle");
    if (btn) {
      btn.innerHTML = t === "dark" ? `${ICON_SUN}<span>浅色</span>` : `${ICON_MOON}<span>深色</span>`;
      btn.title = t === "dark" ? "切换回精致浅色主题" : "切换到深曜石高对比作战大屏";
    }
    if (rerender && state.lastTabPayload) {
      remountCachedTabCharts();
    }
  }

  function remountCachedTabCharts() {
    const cache = state.lastTabPayload;
    if (!cache || cache.tab !== state.activeTab) return;
    if (C && typeof C.disposeAll === "function") C.disposeAll();
    const { tab, env } = cache;
    if (tab === "overview") mountOverviewCharts(env, true);
    else if (tab === "weekly") mountWeeklyCharts(env);
    else if (tab === "operations") mountOperationsCharts(env);
    else if (tab === "products") mountProductsCharts(env);
    else if (tab === "efficiency") mountEfficiencyCharts(env);
    else if (tab === "finance") mountFinanceCharts(env);
    else if (tab === "procurement") mountProcurementCharts(env);
    else if (tab === "fulfillment") mountFulfillmentCharts(env);
    else if (tab === "expenses-roi") mountExpensesRoiCharts(env);
  }

  function closeMobileSidebar() {
    const shell = $("ck-shell");
    if (shell && shell.classList) shell.classList.remove("sb-open-mobile");
  }

  function updateBreadcrumb() {
    const curEl = $("tb-crumb-cur");
    const rootEl = $("tb-crumb-root");
    if (!curEl) return;
    const tid = state.activeTab;
    if (tid.startsWith("m:")) {
      const slug = tid.slice(2);
      const hit = ((state.boot && state.boot.custom_modules) || []).find((m) => m.slug === slug);
      if (rootEl) rootEl.textContent = "自定义专题";
      curEl.textContent = hit ? hit.title : slug;
      return;
    }
    let grpLbl = "首页";
    TAB_GROUPS.forEach((g) => {
      if (g.ids.includes(tid)) grpLbl = g.label;
    });
    if (rootEl) rootEl.textContent = tid === "overview" ? "首页" : grpLbl;
    curEl.textContent = bizTabTitle(tid);
  }

  function renderDisclosure(disc) {
    if (!disc) return;
    const cutoffVal = disc.cutoff_at || "—";
    const caliberVal = bizSanitizeText(disc.caliber_note || "—");
    const parts = [];
    if (disc.note) parts.push(bizSanitizeText(disc.note));
    if (disc.quarantine_pending_rows != null && disc.quarantine_pending_rows > 0) {
      const qAmt = disc.quarantine_pending_amount_cents != null ? C.fmtYuan(disc.quarantine_pending_amount_cents) : "金额待核";
      parts.push(`待核单据 ${disc.quarantine_pending_rows} 行（${qAmt}）`);
    }
    const noteStr = parts.join(" ｜ ");
    if ($("disc-cutoff")) $("disc-cutoff").textContent = `截数时点：${cutoffVal}`;
    if ($("disc-caliber")) $("disc-caliber").textContent = `口径：${caliberVal}`;
    if ($("disc-note")) $("disc-note").textContent = noteStr;
    if ($("pop-cutoff")) $("pop-cutoff").textContent = cutoffVal;
    if ($("pop-caliber")) $("pop-caliber").textContent = caliberVal;
    if ($("pop-note")) $("pop-note").textContent = noteStr || "所有经营指标均由数据库确定性核算生成，缺依据处严格标「待核」。";
  }

  function syncFilterAvailability() {
    const scopeUnsupported =
      state.activeTab === "target-profit" ||
      state.activeTab === "alerts" ||
      state.activeTab === "distill-insights";
    const whEl = $("flt-wh");
    const allowWh =
      !scopeUnsupported &&
      (state.activeTab === "procurement" ||
        state.activeTab === "fulfillment" ||
        String(state.activeTab || "").startsWith("m:"));
    if (whEl) {
      whEl.disabled = !allowWh;
      if (!scopeUnsupported && !allowWh && (whEl.value || state.filters.warehouse)) {
        whEl.value = "";
        state.filters.warehouse = "";
      }
      whEl.title = scopeUnsupported
        ? "当前视角按全公司口径核算，仓库筛选暂不适用"
        : allowWh
          ? ""
          : "仓库筛选仅对库存与仓配视角生效";
    }
    ["flt-dim", "flt-node", "flt-dim-asof", "flt-cat", "flt-sku"].forEach((fid) => {
      const el = $(fid);
      if (!el) return;
      el.disabled = scopeUnsupported;
      el.title = scopeUnsupported
        ? "当前视角按全公司/全品牌或全局预警口径核算，此高级筛选暂不适用"
        : "";
    });
  }

  function updateAdvancedFilterDot() {
    const dot = $("flt-active-dot");
    if (!dot) return;
    const f = state.filters;
    const scopeUnsupported =
      state.activeTab === "target-profit" ||
      state.activeTab === "alerts" ||
      state.activeTab === "distill-insights";
    const allowWh =
      !scopeUnsupported &&
      (state.activeTab === "procurement" ||
        state.activeTab === "fulfillment" ||
        String(state.activeTab || "").startsWith("m:"));
    let cnt = 0;
    if (!scopeUnsupported) {
      if (f.dim_key && f.dim_key !== "route") cnt += 1;
      if (f.dim_node) cnt += 1;
      if (f.dimension_as_of && f.dimension_as_of !== "event_date") cnt += 1;
      if (allowWh && f.warehouse) cnt += 1;
      if (f.category) cnt += 1;
      if (f.sku) cnt += 1;
    }
    if (cnt > 0) {
      dot.textContent = String(cnt);
      if (dot.classList) dot.classList.remove("hidden");
    } else if (dot.classList) {
      dot.classList.add("hidden");
    }
  }

  function updateRoleSidebarUi() {
    const demoMode = isDemoContext();
    const roleWrap = $("sb-demo-role-wrap");
    const demoBtn = $("btn-tb-demo");
    if (roleWrap && roleWrap.classList) roleWrap.classList.toggle("hidden", !demoMode);
    if (demoBtn && demoBtn.classList) demoBtn.classList.toggle("hidden", !demoMode);

    const avatarEl = $("sb-avatar");
    const scopeEl = $("sb-user-scope");
    const idEl = $("hd-identity");

    if (demoMode) {
      const cfg = getActiveRoleCfg();
      if (avatarEl) avatarEl.textContent = cfg.avatar;
      if (idEl) idEl.textContent = `${cfg.name}（脱敏演示）`;
      if (scopeEl) scopeEl.textContent = cfg.scope;
      const sel = $("sb-role-select");
      if (sel && sel.value !== state.demoRole) sel.value = state.demoRole;
    } else if (state.boot) {
      const roleMap = { boss: "老板", admin: "管理员", finance: "财务", ops: "运营", scm: "供应链", sales: "业务员" };
      const rLbl = roleMap[state.boot.role] || state.boot.role || "成员";
      if (avatarEl) avatarEl.textContent = rLbl.slice(0, 1);
      if (idEl) idEl.textContent = `${state.boot.user_id || "已登录"} · ${rLbl}`;
      if (scopeEl) scopeEl.textContent = `${state.boot.tenant_source || "企业数据"} · 数据库行级权限保护`;
    }
  }

  function updateHeaderMeta() {
    if (!state.boot) return;
    const tabs = state.boot.tabs || [];
    const activeTabs = tabs.filter((t) => t.status !== "locked").length;
    const alertTotal = tabs.reduce((acc, t) => acc + Number(t.badge_count || 0), 0);
    const sumEl = $("hd-summary");
    if (sumEl) {
      sumEl.innerHTML = `已开通视角 <b>${activeTabs}/${tabs.length}</b> ｜ 需关注 <b>${alertTotal}</b>`;
    }
    const cov = state.boot.coverage_summary;
    const subEl = $("hd-sub");
    if (subEl) {
      if (state.filters.period_start && state.filters.period_end) {
        subEl.textContent = `${state.filters.period_start} ~ ${API.addDays(state.filters.period_end, -1)}`;
      } else if (state.filters.preset === "30d") {
        subEl.textContent = "近 30 天滚动窗口";
      } else if (state.filters.preset === "7d") {
        subEl.textContent = "近 7 天滚动窗口";
      } else if (cov && cov.history_days > 0 && Array.isArray(cov.date_range) && cov.date_range.length === 2) {
        subEl.textContent = `${cov.date_range[0]} ~ ${cov.date_range[1]}（${cov.history_days}天）`;
      }
    }
    updateRoleSidebarUi();
    updateBreadcrumb();
  }

  function syncTimePillsUi() {
    const host = $("tb-time-pills");
    if (!host || typeof host.querySelectorAll !== "function") return;
    host.querySelectorAll("button[data-time-preset]").forEach((btn) => {
      if (btn.classList) btn.classList.toggle("on", btn.dataset.timePreset === state.timePreset);
    });
  }

  function applyQuickTimePreset(preset) {
    if (!state.boot || !state.boot.filters) return;
    const f = state.boot.filters;
    const cov = state.boot.coverage_summary || {};
    const range = Array.isArray(cov.date_range) && cov.date_range.length === 2 ? cov.date_range : null;
    state.timePreset = preset;

    if (preset === "default") {
      state.filters.preset = "";
      state.filters.period_start = f.default_period_start || "";
      state.filters.period_end = f.default_period_end || "";
      if ($("flt-month")) $("flt-month").value = "";
    } else if (preset === "30d") {
      state.filters.preset = "30d";
      state.filters.period_start = "";
      state.filters.period_end = "";
      if ($("flt-month")) $("flt-month").value = "30d";
    } else if (preset === "90d") {
      const endIso = range ? API.addDays(range[1], 1) : (f.default_period_end || "");
      const startIso = range ? API.addDays(range[1], -89) : (f.default_period_start || "");
      state.filters.preset = "";
      state.filters.period_start = startIso;
      state.filters.period_end = endIso;
      if ($("flt-month")) $("flt-month").value = "";
    } else if (preset === "all") {
      const startIso = range ? range[0] : (f.default_period_start || "");
      const endIso = range ? API.addDays(range[1], 1) : (f.default_period_end || "");
      state.filters.preset = "";
      state.filters.period_start = startIso;
      state.filters.period_end = endIso;
      if ($("flt-month")) $("flt-month").value = "";
    }

    if ($("flt-ps")) $("flt-ps").value = state.filters.period_start;
    if ($("flt-pe")) $("flt-pe").value = state.filters.period_end;
    syncTimePillsUi();
    updateHeaderMeta();
    loadActiveTab();
  }

  function renderNav() {
    syncFilterAvailability();
    updateAdvancedFilterDot();
    updateBreadcrumb();
    const nav = $("ck-nav");
    const allTabs = ((state.boot && state.boot.tabs) || []).filter(
      (t) => canSeeDemoFinance() || (t.id !== "finance" && t.id !== "expenses-roi"),
    );
    const activeTabs = allTabs.filter((t) => t.status !== "locked");
    const lockedTabs = activeTabs.length ? allTabs.filter((t) => t.status === "locked") : [];
    const primaryTabs = activeTabs.length ? activeTabs : allTabs;
    const byId = {};
    primaryTabs.forEach((t) => {
      byId[t.id] = t;
    });

    const roleFocusSet = new Set(
      isDemoContext() && state.demoRole !== "boss" ? getActiveRoleCfg().focusTabs : [],
    );

    const makeTabBtn = (id) => {
      if (id === "alerts") {
        const alertBadge =
          state.alertRadarCount != null && Number(state.alertRadarCount) > 0
            ? `<span class="dot danger">${esc(state.alertRadarCount)}</span>`
            : "";
        const focusCls = roleFocusSet.has("alerts") ? " nav-role-focus" : "";
        return `<button type="button" data-tab="alerts" class="${state.activeTab === "alerts" ? "on" : ""}${focusCls}"><span class="nav-ic">${TAB_ICONS.alerts}</span><span class="nav-lbl">经营预警</span>${alertBadge}</button>`;
      }
      const t = byId[id];
      if (!t) return "";
      const icon = TAB_ICONS[t.id] || svgIc('<circle cx="12" cy="12" r="4"/>');
      const dot =
        t.badge_count > 0
          ? `<span class="dot ${esc(t.badge_level)}">${esc(t.badge_count)}</span>`
          : "";
      const focusCls = roleFocusSet.has(t.id) ? " nav-role-focus" : "";
      return `<button type="button" data-tab="${esc(t.id)}" class="${t.id === state.activeTab ? "on" : ""}${focusCls}"><span class="nav-ic">${icon}</span><span class="nav-lbl">${esc(bizTabTitle(t))}</span>${dot}</button>`;
    };

    const usedIds = new Set(["alerts"]);
    const groupBlocks = [];
    TAB_GROUPS.forEach((grp) => {
      const items = [];
      grp.ids.forEach((id) => {
        if (id === "alerts" || byId[id]) {
          const btnHtml = makeTabBtn(id);
          if (btnHtml) {
            items.push(btnHtml);
            usedIds.add(id);
          }
        }
      });
      if (items.length) {
        groupBlocks.push(`<div class="sb-group-lbl">${esc(grp.label)}</div>${items.join("")}`);
      }
    });

    // 兜底渲染未在分组表里的新视角
    const extraBtns = primaryTabs
      .filter((t) => !usedIds.has(t.id))
      .map((t) => makeTabBtn(t.id))
      .join("");
    const primaryHtml = groupBlocks.join("") + extraBtns;

    const customMods = (state.boot && state.boot.custom_modules) || [];
    const moduleCaps = (state.boot && state.boot.module_caps) || {};
    const maxPinned = Number(moduleCaps.max_pinned || 2);
    const pinnedMods = customMods
      .filter((m) => m.status === "published" && m.pinned)
      .slice(0, maxPinned);

    const pinnedHtml = pinnedMods
      .map((m) => {
        const tid = `m:${m.slug}`;
        return `<button type="button" class="nav-pin-btn ${tid === state.activeTab ? "on" : ""}" data-tab="${esc(tid)}" title="${esc(m.title)}"><span class="nav-ic">★</span><span class="nav-lbl">${esc(m.title)}</span></button>`;
      })
      .join("");

    const customMenuHtml = customMods.length
      ? `
        <div class="nav-more-wrap" id="nav-custom-wrap">
          <button type="button" class="nav-more-btn ${state.activeTab.startsWith("m:") && !pinnedMods.some((m) => `m:${m.slug}` === state.activeTab) ? "on" : ""}" id="btn-nav-custom"><span>★ 我的模块 (${customMods.length})</span><span>▾</span></button>
          <div class="nav-more-menu" id="nav-custom-menu">
            <div class="nav-more-hd">已创建的自定义经营专题</div>
            ${customMods
              .map((m) => {
                const badge = m.status === "published" ? (m.pinned ? "已钉主栏" : "已上架") : "草稿";
                return `<button type="button" class="nav-more-item" data-custom-slug="${esc(m.slug)}"><span>${esc(m.title)}</span><span class="pill ${m.status === "published" ? "p-g" : "p-w"}">${esc(badge)}</span></button>`;
              })
              .join("")}
            ${moduleCaps.can_create ? '<button type="button" class="nav-more-item nav-manage-item" id="btn-nav-manage-mods"><span>⚙ 管理与排序我的模块…</span></button>' : ""}
          </div>
        </div>
      `
      : "";

    const addModHtml = moduleCaps.can_create
      ? '<button type="button" class="nav-add-btn" id="btn-add-module">＋ 自定义专题模块</button>'
      : "";

    const moreHtml = lockedTabs.length
      ? `
        <div class="nav-more-wrap" id="nav-more-wrap">
          <button type="button" class="nav-more-btn" id="btn-nav-more"><span>待开通 (${lockedTabs.length})</span><span>▾</span></button>
          <div class="nav-more-menu" id="nav-more-menu">
            <div class="nav-more-hd">交给 WorkBuddy 导入报表后自动开通</div>
            ${lockedTabs
              .map((t) => {
                const icon = TAB_ICONS[t.id] ? `${TAB_ICONS[t.id]} ` : "";
                return `<button type="button" class="nav-more-item" data-locked-tab="${esc(t.id)}"><span>${icon}${esc(bizTabTitle(t))}</span><span class="pill p-n">开通指引</span></button>`;
              })
              .join("")}
          </div>
        </div>
      `
      : "";

    const rightTools =
      customMenuHtml || addModHtml || moreHtml
        ? `<div class="nav-right-tools">${customMenuHtml}${addModHtml}${moreHtml}</div>`
        : "";

    nav.innerHTML = primaryHtml + pinnedHtml + rightTools;
    nav.querySelectorAll("button[data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.activeTab = btn.dataset.tab;
        closeMobileSidebar();
        renderNav();
        loadActiveTab();
      });
    });
    const customBtn = $("btn-nav-custom");
    const customWrap = $("nav-custom-wrap");
    if (customBtn && customWrap) {
      customBtn.addEventListener("click", (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        const mw = $("nav-more-wrap");
        if (mw) mw.classList.remove("open");
        customWrap.classList.toggle("open");
      });
    }
    nav.querySelectorAll("button[data-custom-slug]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (customWrap) customWrap.classList.remove("open");
        closeMobileSidebar();
        state.activeTab = `m:${btn.dataset.customSlug}`;
        renderNav();
        loadActiveTab();
      });
    });
    const manageBtn = $("btn-nav-manage-mods");
    if (manageBtn) {
      manageBtn.addEventListener("click", () => {
        if (customWrap) customWrap.classList.remove("open");
        closeMobileSidebar();
        openModuleBuilder(null, "manage");
      });
    }
    const addBtn = $("btn-add-module");
    if (addBtn) {
      addBtn.addEventListener("click", () => {
        closeMobileSidebar();
        openModuleBuilder(null, "ai");
      });
    }
    const moreBtn = $("btn-nav-more");
    const moreWrap = $("nav-more-wrap");
    if (moreBtn && moreWrap) {
      moreBtn.addEventListener("click", (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        if (customWrap) customWrap.classList.remove("open");
        moreWrap.classList.toggle("open");
      });
    }
    nav.querySelectorAll("button[data-locked-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (moreWrap) moreWrap.classList.remove("open");
        closeMobileSidebar();
        const tabObj = allTabs.find((t) => t.id === btn.dataset.lockedTab);
        if (tabObj) openLockedTabGuide(tabObj);
      });
    });
  }

  function openAiAdvisorDrawer() {
    if (global.SMBAIAdvisor && typeof global.SMBAIAdvisor.open === "function") {
      global.SMBAIAdvisor.open();
      return;
    }
    const aiBtn = $("btn-ai-workbench");
    const hasMcpBtn = aiBtn && aiBtn.classList && !aiBtn.classList.contains("hidden");
    const alSum = (state.alertRadarData && state.alertRadarData.summary) || {};
    const actCnt = Number(alSum.active_count || 0);
    const critCnt = Number(alSum.critical_count || 0);
    const impText = riskBreakdown(alSum).join(" · ") || "查看分项";
    openDrawer(
      "啄客AI 参谋 · 快捷诊断与工作台",
      `
        <div class="verdict">
          <div class="verdict-body">
            <div class="lb">确定性数据引擎 · 零模型幻觉算账</div>
            <div class="tx">所有经营结论、毛利拆解与预警金额均由底层 SQL 实时核算，点击下方场景直达归因、核验或接入 WorkBuddy / Cursor / Claude。</div>
          </div>
        </div>
        <div class="ai-qa-grid">
          <button type="button" class="ai-qa-card" id="ai-qa-attr">
            <b>本期营收波动归因</b>
            <span>自动对比基期与本期净销变化，关联已核客户现场记录与待查清单。</span>
          </button>
          <button type="button" class="ai-qa-card" id="ai-qa-alerts">
            <b>高危预警处置雷达（${actCnt} 项）</b>
            <span>高危 ${critCnt} 项 · ${esc(impText)}，支持登记跟进与原单核查。</span>
          </button>
          <button type="button" class="ai-qa-card" id="ai-qa-v2">
            <b>今日要办与三因子毛利瀑布</b>
            <span>查看老板今日待决策项、销量/毛利率因子拆解与价格倒挂明细。</span>
          </button>
          <button type="button" class="ai-qa-card" id="ai-qa-wb">
            <b>${hasMcpBtn ? "打开 AI 工作台 (MCP 密钥)" : "接入自有 ERP / AI 助手指南"}</b>
            <span>${hasMcpBtn ? "签发只读密钥，直连 WorkBuddy / Cursor / Claude 提问查数。" : "复制标准化指引，让 WorkBuddy / Cursor 自动导入自家 ERP 导表。"}</span>
          </button>
        </div>
      `,
    );
    const bind = (id, fn) => {
      const el = $(id);
      if (el) el.addEventListener("click", fn);
    };
    bind("ai-qa-attr", () => openAttributionDrawer(""));
    bind("ai-qa-alerts", () => {
      closeDrawer();
      goTab("alerts");
    });
    bind("ai-qa-v2", () => {
      const v2Link = $("hd-v2-link");
      if (v2Link) v2Link.click();
    });
    bind("ai-qa-wb", () => {
      if (hasMcpBtn && aiBtn) {
        aiBtn.click();
      } else {
        const demoBtn = $("btn-tb-demo");
        if (demoBtn && !demoBtn.classList.contains("hidden")) {
          demoBtn.click();
        } else {
          openWorkBuddyGuide(
            "接入自家 ERP 与扩展经营报表",
            "通过 WorkBuddy 按规范核对表头与口径后安全导入，全视角自动点亮。",
            ["std_sales_orders", "std_sales_order_lines", "std_inventory_snapshots"],
          );
        }
      }
    });
  }

  function populateFilters() {
    const f = state.boot.filters;
    state.filters.period_start = f.default_period_start;
    state.filters.period_end = f.default_period_end;
    $("flt-ps").value = f.default_period_start;
    $("flt-pe").value = f.default_period_end;

    const mSel = $("flt-month");
    f.months.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = `month:${m}`;
      opt.textContent = m;
      mSel.appendChild(opt);
    });

    const dSel = $("flt-dim");
    f.dimensions.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.dim_key;
      opt.textContent = d.name || BIZ_DIM_LABELS[d.dim_key] || d.dim_key;
      dSel.appendChild(opt);
    });
    if (f.dimensions.some((d) => d.dim_key === "route")) {
      dSel.value = "route";
      state.filters.dim_key = "route";
    }
    syncDimNodes();

    f.warehouses.forEach((w) => {
      const opt = document.createElement("option");
      opt.value = w;
      opt.textContent = w;
      $("flt-wh").appendChild(opt);
    });
    f.categories.forEach((c) => {
      const opt = document.createElement("option");
      opt.value = c;
      opt.textContent = c;
      $("flt-cat").appendChild(opt);
    });
    const skuSel = $("flt-sku");
    if (
      skuSel &&
      f.skus_total_count &&
      f.skus &&
      f.skus_total_count > f.skus.length &&
      skuSel.options &&
      skuSel.options[0]
    ) {
      skuSel.options[0].textContent = `全部商品（热销前 ${f.skus.length} / 共 ${f.skus_total_count} 品）`;
    }
    f.skus.forEach((s) => {
      const opt = document.createElement("option");
      opt.value = s.sku;
      const nm = String(s.name || "").trim();
      opt.textContent = nm && nm !== s.sku ? `${nm}（${s.sku}）` : s.sku;
      skuSel.appendChild(opt);
    });
    updateAdvancedFilterDot();
  }

  function syncDimNodes() {
    const dk = $("flt-dim").value;
    const nodeSel = $("flt-node");
    nodeSel.innerHTML = '<option value="">全部节点</option>';
    const dim = (state.boot.filters.dimensions || []).find((d) => d.dim_key === dk);
    if (dim) {
      dim.nodes.forEach((n) => {
        const opt = document.createElement("option");
        opt.value = n.code;
        opt.textContent = n.name;
        nodeSel.appendChild(opt);
      });
    }
  }

  function buildAlertAccordion(alerts) {
    if (!alerts || !alerts.length) {
      return '<div class="card"><span class="pos" style="font-weight:600">✅ 当前统计范围内暂无规则触发的异常预警。</span></div>';
    }
    const tabMap = {};
    const lockedSet = new Set();
    ((state.boot && state.boot.tabs) || []).forEach((t) => {
      tabMap[t.id] = bizTabTitle(t);
      if (t.status === "locked") lockedSet.add(t.id);
    });
    return `<div class="al-wrap">${alerts.map((a, idx) => {
      const lv = a.level === "danger" ? "danger" : a.level === "warn" ? "warn" : "info";
      const lvTxt = lv === "danger" ? "危" : lv === "warn" ? "警" : "注";
      const targetName = tabMap[a.tab] || bizTabTitle(a.tab) || "关联视角";
      const isLocked = lockedSet.has(a.tab);
      const openCls = idx < 2 ? "open" : "";
      return `
        <div class="al l-${lv} ${openCls}">
          <div class="al-h" data-toggle-alert="1">
            <div class="lv lv-${lv}">${lvTxt}</div>
            <div class="tt">${esc(bizSanitizeText(a.title))}</div>
            <div class="dp">${esc(targetName)}</div>
            <div class="ar">▶</div>
          </div>
          <div class="al-b">
            <div class="al-row"><div class="k">📊 情况</div><div>${esc(bizSanitizeText(a.detail))}</div></div>
            <div class="al-row"><div class="k">🧭 排查</div><div>${isLocked ? `该视角尚未导入完整报表，可查看「<b>${esc(targetName)}</b>」开通指引。` : `进入「<b>${esc(targetName)}</b>」查看明细并下钻至原始单据核实。`}</div></div>
            <div class="al-foot">
              <span>触发级别：<b>${lv === "danger" ? "高优风险" : lv === "warn" ? "重点关注" : "提示信息"}</b></span>
              <button type="button" class="btn-ghost btn-sm" data-goto="${esc(a.tab)}">${isLocked ? `查看「${esc(targetName)}」开通指引` : `前往「${esc(targetName)}」→`}</button>
            </div>
          </div>
        </div>
      `;
    }).join("")}</div>`;
  }

  function pendingProfitHint(k) {
    if (k.cost_coverage_status === "unverified_returns") return "请核对退货金额及覆盖范围";
    return k.missing_cost_rows > 0 ? "交易成本待核，请核对原单" : "暂无已确认销售明细";
  }

  function buildHealthCards(d) {
    const k = d.kpi || {};
    const lc = d.lifecycle_summary || {};
    const ds = d.distribution_summary || {};
    const st = d.stock_summary || null;
    const role = (state.boot && state.boot.role) || "";
    const isStaff = role !== "sales";

    const cards = [];

    // 1. 终端活跃经营
    const activeNew = Number(lc.active || 0) + Number(lc.new || 0);
    const totalTerm = activeNew + Number(lc.silent || 0) + Number(lc.churn_risk || 0) + Number(lc.never_ordered || 0);
    const activeRate = totalTerm > 0 ? (activeNew / totalTerm) * 100 : null;
    cards.push({
      tab: "operations",
      name: "终端活跃经营",
      badge:
        totalTerm === 0
          ? { text: "待核", cls: "p-n" }
          : Number(lc.silent || 0) + Number(lc.churn_risk || 0) > 0
            ? { text: `预警 ${Number(lc.silent || 0) + Number(lc.churn_risk || 0)} 家`, cls: "p-o" }
            : { text: "稳定", cls: "p-g" },
      valueText: activeRate != null ? `${activeRate.toFixed(1)}%` : "待核",
      pct: activeRate != null ? activeRate : 0,
      color: activeRate != null ? scoreColor(activeRate) : "#94a3b8",
      rule: totalTerm > 0 ? `新开 ${lc.new || 0} + 活跃 ${lc.active || 0} / 总客户 ${totalTerm} 家` : "暂无可统计的客户活跃基数",
    });

    // 2. 商品铺货动销
    const distRate = ds && ds.distribution_rate != null ? Number(ds.distribution_rate) * 100 : null;
    cards.push({
      tab: "products",
      name: "商品铺货动销",
      badge: { text: `${k.active_sku_count || 0} 品动销`, cls: "p-b" },
      valueText: distRate != null ? `${distRate.toFixed(1)}%` : "待核",
      pct: distRate != null ? distRate : 0,
      color: distRate != null ? scoreColor(distRate) : "#94a3b8",
      rule: `终端铺货率 · 覆盖基数 ${ds.terminal_base_count || k.active_store_count || 0} 家门店`,
    });

    // 3. 库存健康周转
    if (isStaff) {
      const stockTotal = st ? Number(st.healthy || 0) + Number(st.stockout_risk || 0) + Number(st.overstock_risk || 0) + Number(st.near_expiry || 0) : 0;
      const stockHealthyPct = stockTotal > 0 ? (Number(st.healthy || 0) / stockTotal) * 100 : null;
      const deadLots = st ? Number(st.expired_dead_stock_lots || 0) : 0;
      cards.push({
        tab: "procurement",
        name: "库存健康周转",
        badge: stockTotal > 0
          ? {
              text: deadLots > 0
                ? `临期 ${st.near_expiry || 0} · 死货 ${deadLots} 批`
                : `缺货 ${st.stockout_risk || 0} · 积压 ${st.overstock_risk || 0}`,
              cls: (st.stockout_risk || 0) > 0 || deadLots > 0 ? "p-o" : "p-g",
            }
          : { text: "待接入", cls: "p-n" },
        valueText: stockHealthyPct != null ? `${stockHealthyPct.toFixed(1)}%` : "待接入",
        pct: stockHealthyPct != null ? stockHealthyPct : 0,
        color: stockHealthyPct != null ? scoreColor(stockHealthyPct) : "#94a3b8",
        rule: stockTotal > 0
          ? `健康项 ${st.healthy || 0} / 监控仓品 ${stockTotal} 项` + (deadLots > 0 ? ` · 已隔离过期死货 ${deadLots} 批` : "")
          : "导入实时库存表后解锁周转诊断",
      });
    }

    // 4. 毛利与成本核对（快消毛利率用独立区间色，绝不套用 0~100 完成度打分；演示切到 ops/scm 时隐藏）
    if (isStaff && canSeeDemoFinance() && k.gross_profit_one_cents !== undefined) {
      const totCost = Number(k.total_cost_rows || 0);
      const covCost = Number(k.covered_cost_rows || 0);
      const covPct = totCost > 0 ? (covCost / totCost) * 100 : null;
      const gpReady = k.gross_profit_one_cents != null && k.gross_margin_one_pct != null;
      const gpMargin = gpReady ? Number(k.gross_margin_one_pct) : null;
      cards.push({
        tab: "finance",
        name: "毛利与成本",
        badge: gpReady
          ? { text: gpMargin >= 20 ? "毛利良好" : gpMargin >= 12 ? "毛利稳健" : gpMargin >= 0 ? "毛利偏薄" : "毛利倒挂", cls: gpMargin >= 20 ? "p-g" : gpMargin >= 12 ? "p-b" : gpMargin >= 0 ? "p-o" : "p-r" }
          : { text: covCost > 0 ? "部分覆盖" : "毛利待核", cls: "p-n" },
        valueText: gpReady
          ? `${gpMargin.toFixed(1)}%`
          : covPct != null && covCost > 0
            ? `${covPct.toFixed(1)}%`
            : "待核",
        pct: gpReady ? Math.min(100, Math.max(6, (Math.max(0, gpMargin) / 40) * 100)) : covPct != null ? covPct : 0,
        color: gpReady ? marginColor(gpMargin) : covPct != null && covCost > 0 ? scoreColor(covPct) : "#94a3b8",
        rule: gpReady
          ? `成本覆盖 ${covCost}/${totCost} 行 · 毛利一 ${C.fmtWan(k.gross_profit_one_cents)}`
          : covCost > 0
            ? `成本覆盖 ${covCost}/${totCost} 行`
            : pendingProfitHint(k),
      });
    }

    // 5. 仓配履约达成（出库单与签收时效）
    const fs = d.fulfillment_summary || null;
    if (isStaff) {
      const fulReady = Boolean(fs && fs.available && fs.order_delivery_rate_pct != null);
      const delivRate = fulReady ? Number(fs.order_delivery_rate_pct) : null;
      const sameDayRate = fs && fs.same_day_rate_pct != null ? Number(fs.same_day_rate_pct) : null;
      const signRate = fs && fs.signed_rate_pct != null ? Number(fs.signed_rate_pct) : null;
      cards.push({
        tab: "fulfillment",
        name: "仓配履约达成",
        badge: fulReady
          ? {
              text: sameDayRate != null ? `当日发 ${sameDayRate.toFixed(0)}%` : `${fs.delivery_count || 0} 单出库`,
              cls: delivRate >= 95 ? "p-g" : delivRate >= 80 ? "p-b" : "p-o",
            }
          : { text: "待接入", cls: "p-n" },
        valueText: delivRate != null ? `${delivRate.toFixed(1)}%` : "待接入",
        pct: delivRate != null ? delivRate : 0,
        color: delivRate != null ? scoreColor(delivRate) : "#94a3b8",
        rule: fulReady
          ? `出库覆盖 ${fs.covered_order_count || 0}/${fs.total_order_count || 0} 单` + (signRate != null ? ` · 签收 ${signRate.toFixed(1)}%` : "")
          : "导入发货出库单后解锁履约核查",
      });
    }

    // 6. 费用与应收健康（费用率 / 应收敞口；演示切到 ops/scm 时隐藏）
    const feeS = d.fee_summary || null;
    if (isStaff && canSeeDemoFinance() && k.gross_profit_one_cents !== undefined) {
      const hasFeeRate = Boolean(feeS && feeS.fee_rate_pct != null);
      const feeRate = hasFeeRate ? Number(feeS.fee_rate_pct) : null;
      const hasAr = k.ar_balance_cents != null;
      const arPending = !hasAr && k.ar_latest_date && k.ar_scope_note;
      const feeTone = feeRate == null ? "#94a3b8" : feeRate <= 10 ? "#1f9d55" : feeRate <= 15 ? "#2f6fde" : "#e8780c";
      cards.push({
        tab: hasFeeRate ? "expenses-roi" : "finance",
        name: "费用与应收健康",
        badge: hasFeeRate
          ? { text: feeRate <= 10 ? "费率健康" : feeRate <= 15 ? "费率受控" : "费率偏高", cls: feeRate <= 10 ? "p-g" : feeRate <= 15 ? "p-b" : "p-o" }
          : hasAr
            ? { text: "应收已接", cls: "p-b" }
            : { text: arPending ? "待核" : "待接入", cls: "p-n" },
        valueText: hasFeeRate ? `${feeRate.toFixed(1)}%` : hasAr ? C.fmtWan(k.ar_balance_cents) : arPending ? "待核" : "待接入",
        pct: hasFeeRate ? Math.max(8, Math.min(100, 100 - feeRate * 3.5)) : hasAr ? 68 : 0,
        color: hasFeeRate ? feeTone : hasAr ? "#2f6fde" : "#94a3b8",
        rule: hasFeeRate
          ? `期间费用 ${C.fmtWan(feeS.total_fee_cents)}` + (hasAr ? ` · 应收 ${C.fmtWan(k.ar_balance_cents)}` : arPending ? ` · ${arPending}` : "")
          : hasAr
            ? `最新应收余额 ${C.fmtYuan(k.ar_balance_cents)}`
            : arPending || "导入费用单与应收表后解锁",
      });
    }

    return `<div class="hgrid">${cards.map((c) => {
      const col = c.color || "#94a3b8";
      return `
        <div class="hc" data-goto="${esc(c.tab)}">
          <div class="hc-top">
            <div class="n">${esc(c.name)}</div>
            <span class="pill ${esc(c.badge.cls)}">${esc(c.badge.text)}</span>
          </div>
          <div class="sc" style="color:${col}">${esc(c.valueText)}</div>
          <div class="bar"><i style="width:${Math.max(4, Math.min(100, c.pct)).toFixed(1)}%;background:${col}"></i></div>
          <div class="ru">${esc(c.rule)}</div>
        </div>
      `;
    }).join("")}</div>`;
  }

  function buildModuleChain(modules) {
    if (!modules || !modules.length) return "";
    const idTabMap = {
      l1_sales: "operations",
      l1_efficiency: "efficiency",
      l1_stock: "procurement",
      l2_fulfill: "fulfillment",
      l3_finance: "finance",
    };
    const visibleMods = canSeeFinanceUi()
      ? modules
      : modules.filter((m) => m.id !== "l3_finance");
    return `<div class="chain">${visibleMods.map((m) => {
      const st = m.status === "ready" ? "ready" : m.status === "partial" ? "partial" : "locked";
      const badge = st === "ready" ? '<span class="pill p-g">已开通 ✓</span>' : st === "partial" ? '<span class="pill p-o">部分可用</span>' : '<span class="pill p-n">待补报表</span>';
      const target = idTabMap[m.id] || "data-ontology";
      const stageName = BIZ_STAGE_LABELS[m.stage] || m.stage;
      return `
        <div class="nd ${st}" data-goto="${esc(target)}">
          <div class="a"><span>${esc(stageName)}</span>${badge}</div>
          <div class="b">${esc(m.title)}</div>
          <div class="c">${st === "ready" ? "已就绪" : st === "partial" ? "核心可用" : "补报表开通"}</div>
        </div>
      `;
    }).join("")}</div>`;
  }

  function getTimeGreeting() {
    try {
      const h = new Date().getHours();
      if (h < 12) return "早上好";
      if (h < 18) return "下午好";
      return "晚上好";
    } catch (_e) {
      return "您好";
    }
  }

  function canSeeDemoFinance() {
    return !isDemoContext() || state.demoRole === "boss" || state.demoRole === "finance";
  }

  function canSeeProcurementCost() {
    if (!isDemoContext()) return true;
    return state.demoRole === "boss" || state.demoRole === "finance" || state.demoRole === "scm";
  }

  function canSeeFinanceUi() {
    if (!canSeeDemoFinance()) return false;
    if (isDemoContext()) return true;
    const role = (state.boot && state.boot.role) || "boss";
    return role === "boss" || role === "finance" || role === "admin";
  }

  function demoRoleParams(base) {
    const out = Object.assign({}, base || {});
    if (isDemoContext() && state.demoRole) {
      out.demo_role_focus = state.demoRole;
    }
    return out;
  }

  function buildMorningBriefHtml(d, alertSummary) {
    const k = (d && d.kpi) || {};
    const showFin = canSeeDemoFinance();
    const parts = [];
    if (k.net_sales_cents != null) {
      parts.push(`本期净销 <b>${esc(fmtMoneyText(k.net_sales_cents))}</b>`);
    }
    if (showFin && k.gross_profit_one_cents != null) {
      const gmStr = k.gross_margin_one_pct != null ? `（毛利率 ${Number(k.gross_margin_one_pct).toFixed(1)}%）` : "";
      const hl = k.gross_profit_one_cents < 0 ? "hero-hl-neg" : "hero-hl-pos";
      parts.push(`已核毛利一 <b class="${hl}">${esc(fmtMoneyText(k.gross_profit_one_cents))}</b>${esc(gmStr)}`);
    }
    if (k.return_rate_pct != null) {
      const retCls = Number(k.return_rate_pct) > 5 ? "hero-hl-neg" : "hero-hl-pos";
      parts.push(`退货率 <b class="${retCls}">${Number(k.return_rate_pct).toFixed(1)}%</b>`);
    }
    if (k.active_store_count != null && k.valid_order_count != null) {
      parts.push(`覆盖 <b>${esc(k.active_store_count)}</b> 家店 / <b>${esc(k.valid_order_count)}</b> 单`);
    }

    let riskSentence = "";
    if (alertSummary && Number(alertSummary.active_count || 0) > 0) {
      const impStr = esc(riskBreakdown(alertSummary).join(" · "));
      const critStr = Number(alertSummary.critical_count || 0) > 0 ? `（含 <b class="hero-hl-neg">${alertSummary.critical_count} 项高危</b>）` : "";
      riskSentence = `；当前待处置预警 <b class="hero-hl-warn">${alertSummary.active_count} 项</b>${critStr}${impStr ? `，${impStr}` : ""}，建议早会优先跟进处置。`;
    } else if (alertSummary && Number(alertSummary.active_count || 0) === 0) {
      riskSentence = showFin
        ? `；<b class="hero-hl-pos">当前无高危经营异常</b>，重点关注铺货拓店与毛利优化。`
        : `；<b class="hero-hl-pos">当前无高危经营异常</b>，重点关注铺货拓店与终端履约。`;
    } else {
      riskSentence = `；${esc(getActiveRoleCfg().focusHint)}。`;
    }

    if (!parts.length) {
      return esc(bizSanitizeText((d && d.verdict) || "正在汇总当前统计区间经营表现。"));
    }
    return parts.join("，") + riskSentence;
  }

  // ── 视角渲染器 ──
  function renderOverview(env) {
    if (env.availability.status === "locked") return missBox("经营总览", env.availability);
    const d = env.data;
    const k = d.kpi || {};
    if (k.return_coverage_status === "no_data") {
      return `<div class="verdict org"><div class="verdict-body"><div class="lb">本期销售待核</div><div class="tx">${esc(d.verdict)}</div></div></div>`;
    }
    if (d.mode === "partial_scope") {
      const capNotes = (d.capability_notes || []).map((n) => `<li>${esc(n)}</li>`).join("");
      const stockRows = (d.stock_items || []).map((x) => `<tr><td>${esc(x.snapshot_date)}</td><td>${esc(x.warehouse_name)}</td><td>${esc(x.sku)} · ${esc(x.product_name)}</td><td>${x.on_hand != null ? x.on_hand : "待核"}</td><td>${x.allocated != null ? x.allocated : "待核"}</td><td><b>${x.available != null ? x.available : "待核"}</b></td></tr>`).join("");
      const delivRows = (d.delivery_headers || []).map((x) => `<tr><td>${esc(x["发货单号"] || x.doc_no || "-")}</td><td>${esc(x["订单号"] || "-")}</td><td>${esc(x["发货日期"] || x["发货时间"] || "-")}</td><td>${esc(x["客户"] || "-")}</td><td>${esc(x["发货单状态"] || "-")}</td><td>${esc(x["发货金额"] != null ? x["发货金额"] : "-")}</td></tr>`).join("");
      const monthlyRows = (d.monthly_reports || []).map((x) => {
        const subject = x["员工"] || x["业务员"] || x["客户"] || x["客户名称"] || "-";
        const item = x["商品名称"] || x["商品"] || x["品牌"] || "汇总口径";
        const qty = x["销量"] || x["数量"] || x["订单数"] || "-";
        const amt = x["销售金额"] || x["金额"] || x["销售额"] || "-";
        return `<tr><td>${esc(x["月份"] || x["统计月份"] || "-")}</td><td>${esc(subject)}</td><td>${esc(item)}</td><td>${esc(qty)}</td><td><b>${esc(amt)}</b></td></tr>`;
      }).join("");
      const posStockRows = (d.pos_stock_items || []).map((x) => `<tr><td>${esc(x["商品名"] || x["商品名称"] || "-")}</td><td>${esc(x["条码"] || x["商品条码"] || "-")}</td><td>${esc(x["单位"] || x["库存单位"] || "-")}</td><td>${esc(x["仓库库存"] != null ? x["仓库库存"] : "-")}</td><td><b>${esc(x["总库存"] != null ? x["总库存"] : "-")}</b></td></tr>`).join("");
      const posOutRows = (d.pos_outbounds || []).map((x) => `<tr><td>${esc(x["创建时间"] || x["出库时间"] || "-")}</td><td>${esc(x["出库单号"] || "-")}</td><td>${esc(x["出库类型"] || "-")}</td><td>${esc(x["商品名"] || x["商品名称"] || "-")}</td><td>${esc(x["仓库"] || "-")}</td><td><b>${esc(x["出库数量/重量"] || x["出库数量"] || "-")}</b></td></tr>`).join("");
      const summaryRows = (d.sales_summaries || []).map((x) => `<tr><td>${esc(x["日期"] || x["业务日期"] || "-")}</td><td>${esc(x["订单数"] != null ? x["订单数"] : "-")}</td><td>${esc(x["销售额"] != null ? x["销售额"] : (x["销售金额"] != null ? x["销售金额"] : "-"))}</td><td>${esc(x["退款金额"] != null ? x["退款金额"] : "-")}</td><td><b>${esc(x["净销售额"] != null ? x["净销售额"] : (x["实收金额"] != null ? x["实收金额"] : "-"))}</b></td></tr>`).join("");
      const snapDates = (k.stock_snapshot_dates || []).join("、") || "最新快照";
      return `
        ${missBox("最小单表起步模式（仅开放已有报表范围）", env.availability)}
        <div class="verdict org"><div class="verdict-body"><div class="lb">一句话经营结论</div><div class="tx">${esc(d.verdict)}</div></div></div>
        <div class="grid g4">
          ${kpiBox("期间净销售额", "待核", "未导出销售明细与退货凭据", "warn", "o", { badgeText: "待补表", badgeCls: "p-o" })}
          ${kpiBox("库存快照条数", `${k.stock_row_count || 0} 条`, `时点快照（${snapDates}）`, "", "b", { badgeText: "已接入", badgeCls: "p-b" })}
          ${kpiBox("发货单头 / 月报", `${k.delivery_header_count || 0} / ${k.monthly_report_count || 0}`, "已按期间过滤 · 保留原始粒度", "", "b")}
          ${kpiBox("云收银库存/出库/汇总", `${k.pos_stock_count || 0} / ${k.pos_outbound_count || 0} / ${k.sales_summary_count || 0}`, "出库与汇总按所选期间过滤", "", "b")}
        </div>
        ${card("能力与口径边界（当前能看什么 / 缺什么）", `<ul style="padding-left:18px;line-height:1.8">${capNotes}</ul>`)}
        ${stockRows ? `<div style="margin-top:14px">${card("库存查询快照（实物 / 占用 / 可售）", `<div class="tw"><table><thead><tr><th>快照日期</th><th>仓库</th><th>商品</th><th>实物库存</th><th>占用库存</th><th>可售库存</th></tr></thead><tbody>${stockRows}</tbody></table></div>`, `时点快照日：${snapDates}`)}</div>` : ""}
        ${delivRows ? `<div style="margin-top:14px">${card("发货单单头（缺 SKU 不拆商品行）", `<div class="tw"><table><thead><tr><th>发货单号</th><th>订单号</th><th>发货日期</th><th>客户</th><th>状态</th><th>发货金额(元)</th></tr></thead><tbody>${delivRows}</tbody></table></div>`)}</div>` : ""}
        ${monthlyRows ? `<div style="margin-top:14px">${card("月报汇总记录（保留月粒度）", `<div class="tw"><table><thead><tr><th>月份</th><th>员工/客户</th><th>商品/口径</th><th>订单/销量</th><th>销售金额(元)</th></tr></thead><tbody>${monthlyRows}</tbody></table></div>`)}</div>` : ""}
        ${posStockRows ? `<div style="margin-top:14px">${card("云收银商品库存快照（时点快照）", `<div class="tw"><table><thead><tr><th>商品名</th><th>条码</th><th>单位</th><th>仓库库存</th><th>总库存</th></tr></thead><tbody>${posStockRows}</tbody></table></div>`)}</div>` : ""}
        ${posOutRows ? `<div style="margin-top:14px">${card("云收银仓储出库明细（按期间过滤）", `<div class="tw"><table><thead><tr><th>出库时间</th><th>出库单号</th><th>出库类型</th><th>商品名</th><th>仓库</th><th>出库数量/重量</th></tr></thead><tbody>${posOutRows}</tbody></table></div>`)}</div>` : ""}
        ${summaryRows ? `<div style="margin-top:14px">${card("官方销售汇总（同期对账基准，按期间过滤）", `<div class="tw"><table><thead><tr><th>日期</th><th>订单数</th><th>销售额(元)</th><th>退款金额(元)</th><th>净销售额(元)</th></tr></thead><tbody>${summaryRows}</tbody></table></div>`)}</div>` : ""}
      `;
    }
    if (d.mode === "header_only") {
      const hdrRows = (d.header_orders || []).map((o) => `<tr><td>${docLinkHtml(o.doc_no, o.detail_url, "sales_order")}</td><td>${esc(o.business_date)}</td><td>${esc(o.customer_name)}</td><td>${o.header_order_amount_cents != null ? C.fmtYuan(o.header_order_amount_cents) : "金额待核"}</td><td>${esc(o.header_amount_source || "订单单头")}</td><td>${esc(o.order_status)}</td></tr>`).join("");
      const execRows = (d.execution_records || []).map((r) => `<tr><td><b>${esc(r.title)}</b></td><td>${r.row_count} 条</td><td class="l">${esc(r.note)}</td></tr>`).join("");
      const capNotes = (d.capability_notes || []).map((n) => `<li>${esc(n)}</li>`).join("");
      const hdrCards = [
        kpiBox("期间净销售额", "待核", "缺销售商品明细行与退货凭据", "warn", "o", { badgeText: "待核", badgeCls: "p-o" }),
        kpiBox("直营订单单头数", `${k.header_order_count || 0} 单`, d.header_orders_truncated ? `展示前 ${d.header_orders_display_limit || 100} 单 · 客户 ${k.active_store_count || 0} 家` : `覆盖客户 ${k.active_store_count || 0} 家`, "", "b", { badgeText: `${k.active_store_count || 0} 家店`, badgeCls: "p-b" }),
        moneyKpiBox("单头订货总额", k.header_order_amount_cents, [k.missing_header_amount_count ? `另有 ${k.missing_header_amount_count} 单金额待核` : "", k.pending_header_order_count ? `已排除 ${k.pending_header_order_count} 单待审批` : ""].filter(Boolean).join(" · ") || "按已确认直营订单汇总（非净销售）", "", "g", { badgeText: "单头口径", badgeCls: "p-g" }),
        kpiBox("毛利一", "待核", "缺销售明细与交易成本", "", "n", { badgeText: "缺明细", badgeCls: "p-n" }),
      ];
      return `
        ${missBox("单头订货与执行口径（缺商品明细行）", env.availability)}
        <div class="verdict org"><div class="verdict-body"><div class="lb">一句话经营结论</div><div class="tx">${esc(d.verdict)}</div></div></div>
        <div class="grid g4">${hdrCards.join("")}</div>
        <div class="grid g2" style="margin-top:14px">
          ${card("直营订单单头明细（点击原单查订货金额）", `<div class="tw"><table><thead><tr><th>原单号</th><th>业务日期</th><th>客户</th><th>订货金额</th><th>来源口径</th><th>状态</th></tr></thead><tbody>${hdrRows || '<tr><td colspan="6" class="l">暂无单头订单</td></tr>'}</tbody></table></div>`)}
          ${card("已接入执行与月报记录（能回答什么）", `<ul style="padding-left:18px;line-height:1.8;margin-bottom:10px">${capNotes}</ul><div class="tw"><table><thead><tr><th>来源记录</th><th>行数</th><th class="l">口径说明</th></tr></thead><tbody>${execRows || '<tr><td colspan="3" class="l">暂无辅助记录</td></tr>'}</tbody></table></div>`)}
        </div>
      `;
    }

    const retTitle = k.gross_sales_cents == null
      ? "尚无已确认销售行 · 净销与毛销待核"
      : (k.return_coverage_status && k.return_coverage_status !== "complete" ? "缺售后覆盖 · 净销待核" : `退前毛销 ${fmtMoneyText(k.gross_sales_cents)} · 悬停看精确原值`);
    const distRatePct = d.distribution_summary && d.distribution_summary.distribution_rate != null
      ? Number(d.distribution_summary.distribution_rate) * 100
      : null;

    const kpiCards = [
      moneyKpiBox("期间净销售额", k.net_sales_cents, retTitle, k.net_sales_cents == null ? "warn" : "", k.net_sales_cents == null ? "o" : "b", {
        badgeText: k.return_rate_pct != null ? `退货率 ${Number(k.return_rate_pct).toFixed(1)}%` : "净销售",
        badgeCls: k.return_rate_pct == null ? "p-n" : (Number(k.return_rate_pct) > 5 ? "p-r" : "p-b"),
      }),
      moneyKpiBox("退前毛销售", k.gross_sales_cents, k.pending_confirmation_order_count ? `另有待审 ${k.pending_confirmation_order_count} 单 (${k.pending_confirmation_amount_cents == null ? "金额待核" : fmtMoneyText(k.pending_confirmation_amount_cents)})` : (k.gross_sales_cents == null ? "待核（无已确认销售明细行）" : "已财务确认订单行汇总"), k.gross_sales_cents == null ? "warn" : "", "b", {
        badgeText: `${k.valid_order_count || 0} 单`,
        badgeCls: "p-b",
      }),
      moneyKpiBox("销退金额", k.returns_cents, k.return_rate_pct != null ? `占退前毛销售 ${fmtPct(k.return_rate_pct)}` : (k.return_coverage_note || "售后资料待核"), k.return_rate_pct == null ? "warn" : (Number(k.return_rate_pct) > 5 ? "warn" : ""), k.return_rate_pct == null ? "o" : (Number(k.return_rate_pct) > 5 ? "r" : "g"), {
        badgeText: k.return_rate_pct != null ? (Number(k.return_rate_pct) > 5 ? "退货偏高" : "退货受控") : "待核",
        badgeCls: k.return_rate_pct == null ? "p-o" : (Number(k.return_rate_pct) > 5 ? "p-r" : "p-g"),
      }),
      kpiBox("活跃终端 / 订单", `${k.active_store_count || 0}`, `有效订单 ${k.valid_order_count || 0} 单 · 动销 ${k.active_sku_count || 0} 品`, "", "b", {
        rawValHtml: `${esc(k.active_store_count || 0)}<span class="unit">家</span>`,
        badgeText: `${k.active_sku_count || 0} 品动销`,
        badgeCls: "p-p",
      }),
      kpiBox("终端铺货率", distRatePct != null ? `${distRatePct.toFixed(1)}%` : "待核", `基数 ${(d.distribution_summary && d.distribution_summary.terminal_base_count) || 0} 家终端门店`, distRatePct != null && distRatePct >= 80 ? "pos" : "", distRatePct != null && distRatePct >= 80 ? "g" : "y", {
        rawValHtml: distRatePct != null ? `${distRatePct.toFixed(1)}<span class="unit">%</span>` : "待核",
        badgeText: distributionGrade(distRatePct).label,
        badgeCls: distributionGrade(distRatePct).cls,
      }),
    ];
    const showDemoFin = canSeeDemoFinance();
    if (showDemoFin && k.gross_profit_one_cents !== undefined) {
      if (k.gross_profit_one_cents == null) {
        kpiCards.push(kpiBox("毛利一", "待核", pendingProfitHint(k), "", "n"));
      } else if (k.cost_coverage_status === "partial") {
        kpiCards.push(moneyKpiBox("毛利一（部分）", k.gross_profit_one_cents, `成本覆盖 ${k.covered_cost_rows || 0}/${k.total_cost_rows || 0} 行`, k.gross_profit_one_cents < 0 ? "neg" : "pos", k.gross_profit_one_cents < 0 ? "r" : "g", {
          badgeText: `毛利率 ${fmtPct1(k.gross_margin_one_pct)}`,
          badgeCls: k.gross_profit_one_cents < 0 ? "p-r" : "p-g",
        }));
      } else {
        kpiCards.push(moneyKpiBox("毛利一", k.gross_profit_one_cents, `已核成本销售毛利 · 悬停看分`, k.gross_profit_one_cents < 0 ? "neg" : "pos", k.gross_profit_one_cents < 0 ? "r" : "g", {
          badgeText: `毛利率 ${fmtPct1(k.gross_margin_one_pct)}`,
          badgeCls: k.gross_profit_one_cents < 0 ? "p-r" : "p-g",
        }));
      }
    }
    if (showDemoFin && k.gross_profit_two_cents !== undefined) {
      kpiCards.push(moneyKpiBox("净额毛利二", k.gross_profit_two_cents, `已冲减成本披露 ${fmtMoneyText(k.cost_offset_cents)}`, k.gross_profit_two_cents < 0 ? "neg" : "pos", k.gross_profit_two_cents < 0 ? "r" : "g", {
        badgeText: "含返利费净",
        badgeCls: k.gross_profit_two_cents < 0 ? "p-r" : "p-g",
      }));
    }
    if (showDemoFin && k.ar_balance_cents !== undefined) {
      kpiCards.push(arKpiBox(k));
    }

    const topList = d.route_distribution || [];
    const netTotal = Number(k.net_sales_cents || 0);
    let routeSoHtml = "";
    if (topList.length && netTotal > 0) {
      const top10Slice = topList.slice(0, 10);
      const allNonNeg = top10Slice.every((r) => Number(r.net_sales_cents || 0) >= 0);
      const top3Sum = topList.slice(0, 3).reduce((acc, r) => acc + Number(r.net_sales_cents || 0), 0);
      const top10Sum = top10Slice.reduce((acc, r) => acc + Number(r.net_sales_cents || 0), 0);
      if (allNonNeg && top10Sum <= netTotal) {
        const t3Pct = ((top3Sum / netTotal) * 100).toFixed(1);
        const t10Pct = ((top10Sum / netTotal) * 100).toFixed(1);
        routeSoHtml = `<b>头部集中度解读</b>：前 3 名合计贡献 <b>${C.fmtWan(top3Sum)}</b>（占期间净销 <b>${t3Pct}%</b>），前 ${top10Slice.length} 名合计占 <b>${t10Pct}%</b>。`;
      }
    }

    const hasCostSankey = showDemoFin && k.gross_profit_one_cents != null && Number(k.covered_cost_rows || 0) > 0;
    const sankeyMeta = hasCostSankey ? "净销售 → 成本 / 毛利一" : "毛销售 → 净销售 → 头部贡献";
    let sankeySo = "";
    if (hasCostSankey && k.gross_sales_cents != null && Number(k.gross_sales_cents) > 0) {
      const grossV = Number(k.gross_sales_cents);
      const costV = Number(k.confirmed_cost_cents || 0);
      const gp1V = Number(k.gross_profit_one_cents || 0);
      const retV = Number(k.returns_cents || 0);
      const netV = k.net_sales_cents != null ? Number(k.net_sales_cents) : null;
      const missRows = Number(k.missing_cost_rows || 0);
      if (missRows > 0) {
        sankeySo = `<b>营收拆解（部分交易成本待核）</b>：退前毛销 <b>${C.fmtWan(grossV)}</b>${retV > 0 && netV != null ? `（扣减销退 <b>${fmtMoneyText(retV)}</b> 后净销 <b>${C.fmtWan(netV)}</b>）` : ""}；已核部分成本 <b>${C.fmtWan(costV)}</b>，已核部分毛利 <b>${C.fmtWan(gp1V)}</b>，<b>另有 ${missRows} 条明细的交易成本待核，未计入成本与毛利</b>。`;
      } else {
        const baseV = retV > 0 && netV != null && netV > 0 ? netV : grossV;
        const baseLbl = retV > 0 && netV != null && netV > 0 ? "净销" : "退前毛销";
        const costPct = ((costV / baseV) * 100).toFixed(1);
        const gp1Pct = ((gp1V / baseV) * 100).toFixed(1);
        sankeySo = `<b>营收拆解</b>：${retV > 0 && netV != null ? `退前毛销 <b>${C.fmtWan(grossV)}</b> 扣减销退 <b>${fmtMoneyText(retV)}</b> 后` : ""}${baseLbl} <b>${C.fmtWan(baseV)}</b>（已核成本 <b>${C.fmtWan(costV)}</b> 占 ${costPct}%，毛利一 <b>${C.fmtWan(gp1V)}</b> 占 ${gp1Pct}%）。`;
      }
    }

    const stSum = d.stock_summary || {};
    const lcSum = d.lifecycle_summary || {};
    const silentTot = Number(lcSum.silent || 0) + Number(lcSum.churn_risk || 0);
    const healthNotes = [];
    if (distRatePct != null) healthNotes.push(`终端铺货率 <b>${distRatePct.toFixed(1)}%</b>`);
    if (silentTot > 0) healthNotes.push(`沉默/流失预警 <b>${silentTot} 家</b>`);
    if (Number(stSum.overstock_risk || 0) > 0 || Number(stSum.near_expiry || 0) > 0) {
      healthNotes.push(`库存积压 <b>${stSum.overstock_risk || 0}</b> · 临期 <b>${stSum.near_expiry || 0}</b> 项`);
    }
    const healthSoHtml = healthNotes.length
      ? `<b>体检摘要</b>：${healthNotes.join("，")}；点击任意板块卡片可直达明细核查。`
      : "";

    const isRouteDist = d.distribution_mode === "dimension" || d.distribution_mode === "order_route";
    const routeTitle = isRouteDist ? "区域 / 线路净销售排行" : "TOP 终端门店净销售排行";
    const routeMeta =
      d.distribution_mode === "order_route"
        ? "来自销售单区域"
        : d.distribution_mode === "dimension"
          ? BIZ_DIM_LABELS[d.effective_dim_key] || d.effective_dim_key || "区域维度"
          : "门店排行";

    const roleCfg = getActiveRoleCfg();
    const whoGreet = isDemoContext()
      ? `${getTimeGreeting()}，${roleCfg.greeting}`
      : `${getTimeGreeting()}，${(state.boot && state.boot.user_id) || "老板"}`;
    const activeTabsCnt = ((state.boot && state.boot.tabs) || []).filter((t) => t.status !== "locked").length;
    const totalTabsCnt = ((state.boot && state.boot.tabs) || []).length;
    const heroEyebrowTxt = `${roleCfg.name} · 已开通 ${activeTabsCnt}/${totalTabsCnt} 经营视角`;
    const heroMetaTxt = roleCfg.focusHint;

    const tpBanner = showDemoFin && d.overview_target_banner ? d.overview_target_banner : null;
    const tpBannerHtml = tpBanner
      ? `<div class="ov-tp-banner" role="region" aria-label="目标与毛利当月摘要">
          <div class="ov-tp-banner-meta">
            <span class="tp-chip is-brand">${esc(tpBanner.anchor_period || "")} 目标与毛利</span>
            <span>已定标准 <b>${esc(tpBanner.confirmed_std_brand_count || 0)}</b> 个品牌</span>
            ${tpBanner.total_margin_gap_cents != null ? `<span>差标准毛利 <b class="${Number(tpBanner.total_margin_gap_cents) > 0 ? "tp-num-neg" : "tp-num-pos"}">${esc(C.fmtWan(tpBanner.total_margin_gap_cents))}</b></span>` : ""}
            ${Number(tpBanner.rebate_hold_brand_count || 0) > 0 ? `<span>靠厂投兜底 <b>${esc(tpBanner.rebate_hold_brand_count)}</b> 个</span>` : ""}
          </div>
          <button type="button" class="tp-btn" data-goto="target-profit">查看目标与毛利 →</button>
        </div>`
      : "";

    return `
      <section class="hero-brief" aria-label="AI 经营晨报">
        <div class="hero-left">
          <div class="hero-eyebrow"><span class="hero-live-dot" aria-hidden="true"></span><span>${esc(heroEyebrowTxt)}</span></div>
          <div>
            <div class="hero-title">${esc(whoGreet)}</div>
            <div class="hero-meta">${esc(heroMetaTxt)}</div>
          </div>
          <div class="hero-actions">
            <button type="button" class="hero-btn-glass" id="btn-ov-attr">${ICON_ACTIVITY}<span>经营波动归因</span></button>
            <button type="button" class="hero-btn-accent" data-goto="alerts" id="btn-ov-go-alerts">${ICON_BELL}<span>今日预警处置 →</span></button>
          </div>
        </div>
        <div class="hero-right">
          <div class="hero-ai-head">
            <span class="hero-ai-badge">${ICON_SPARK}<span>AI 经营晨报</span></span>
            <span class="hero-ai-tag">确定性单据核算</span>
          </div>
          <div class="hero-verdict-txt" id="ov-brief-text">${buildMorningBriefHtml(d, state.alertRadarData && state.alertRadarData.summary)}</div>
        </div>
      </section>

      <div class="grid ${kpiGridClass(kpiCards.length)}">${kpiCards.join("")}</div>
      ${tpBannerHtml}

      <section class="grid g-battle" aria-label="早会预警与今日行动闭环">
        <div id="ov-alert-radar-slot" class="battle-panel" aria-label="经营预警雷达（统一入口 · 数据自动推导）">
          <div class="battle-hd"><div class="battle-title">预警中心</div></div>
          <div class="sub">${canSeeFinanceUi() ? "正在按利润贡献与库存动销流速核算高价值经营预警…" : "正在按终端复购与库存动销流速核算经营预警…"}</div>
        </div>
        <div id="ov-action-board-slot" class="battle-panel">
          <div class="battle-hd"><div class="battle-title">今日要办与行动追踪</div></div>
          <div class="sub">正在同步今日待决策任务与核验处置进度…</div>
        </div>
      </section>

      ${sec("03", "经营板块体检与客户结构", "点击任意板块卡片直达明细核查")}
      <div class="grid g12">
        ${card("核心经营板块体检", buildHealthCards(d), "点击卡片直达对应视角", "", healthSoHtml)}
        ${card("铺货达成仪与终端生命周期", '<div class="dual-viz"><div id="ov-gauge" class="ch s"></div><div class="dual-viz-sub">客户生命周期分布（新开 / 活跃 / 沉默 / 流失）</div><div id="ov-life-donut" class="ch s"></div></div>', "核心健康锚点")}
      </div>

      ${sec("04", "营收结构与头部贡献", "按确定性单据核算")}
      <div class="grid g12">
        ${card(routeTitle, '<div id="ov-route" class="ch"></div>', routeMeta, "", routeSoHtml)}
        ${card("期间营收与结构流向", '<div id="ov-sankey" class="ch"></div>', sankeyMeta, "", sankeySo)}
      </div>

      ${(d.modules || []).length ? `${sec("05", "经营模块开通与数据就绪总览", "按需补齐报表自动点亮")}${card("已开通与待扩展经营模块", buildModuleChain(d.modules), "点击模块直达对应视角")}` : ""}
    `;
  }

  function formatAttributionPeriodSub(pair, endInclusive) {
    if (!Array.isArray(pair) || pair.length < 2) return "";
    const s = String(pair[0] || "");
    if (endInclusive) return `${s}~${endInclusive}`;
    const e = String(pair[1] || "");
    if (e > s && API && typeof API.addDays === "function") {
      return `${s}~${API.addDays(e, -1)}`;
    }
    return `${s}~${e}`;
  }

  async function openAttributionDrawer(sku, productName, scopeFilters) {
    const reqSeq = (openAttributionDrawer._seq = (openAttributionDrawer._seq || 0) + 1);
    const dispTitle = productName || sku;
    const drawerToken = openDrawer(
      dispTitle ? `商品波动归因 · ${dispTitle}` : "经营波动归因",
      '<div class="loading-box">正在对比期次并检索已核现场事实…</div>',
    );
    const isDrawerStillMine = () => {
      if (reqSeq !== openAttributionDrawer._seq) return false;
      if (
        typeof drawerToken === "number" &&
        typeof openDrawer._sessionSeq === "number" &&
        drawerToken !== openDrawer._sessionSeq
      ) {
        return false;
      }
      if (
        typeof drawerToken === "number" &&
        typeof activeDrawerSessionSeq === "number" &&
        drawerToken !== activeDrawerSessionSeq
      ) {
        return false;
      }
      if (typeof $ === "function") {
        const dr = $("ck-drawer");
        if (
          dr &&
          dr.classList &&
          typeof dr.classList.contains === "function" &&
          dr.classList.contains("hidden")
        ) {
          return false;
        }
      }
      return true;
    };
    try {
      const baseFilters = scopeFilters && typeof scopeFilters === "object" ? scopeFilters : state.filters;
      const q = { ...baseFilters };
      if (sku) q.sku = sku;
      const res = await API.get("/api/workbench/attribution", q);
      if (!isDrawerStillMine()) return;
      const badgeCls = res.conclusion === "PENDING_DECISION" ? "p-b" : res.conclusion === "INSUFFICIENT_EVIDENCE" ? "p-o" : "p-g";
      const conclText = BIZ_CONCLUSION_LABELS[res.conclusion] || res.conclusion;
      const factsHtml = (res.verified_facts || []).length
        ? res.verified_facts.map((f) => `<div class="card" style="margin-bottom:8px"><b>${esc(f.customer_name)}</b> <span class="pill p-g">${esc(f.fact_kind)}</span><p style="margin:4px 0">${esc(f.fact_text)}</p><small>原单：${renderMultiDocLinks(f.order_links || [], "sales_order")}</small></div>`).join("")
        : '<p class="warn">暂无已确认的客户或商品现场记录。</p>';
      const causesHtml = (res.unverified_causes || []).map((c) => `<li>${esc(bizSanitizeText(c))}</li>`).join("");
      const storeLabel = res.store_name ? String(res.store_name) : "";
      const resolvedTitle = dispTitle && storeLabel
        ? `商品波动归因 · ${storeLabel} · ${dispTitle}`
        : dispTitle
          ? `商品波动归因 · ${dispTitle}`
          : storeLabel
            ? `门店波动归因 · ${storeLabel}`
            : "经营波动归因";
      const curPeriodSub = formatAttributionPeriodSub(res.current_period, res.current_end_inclusive);
      const basePeriodSub = formatAttributionPeriodSub(res.baseline_period, res.baseline_end_inclusive);
      openDrawer(resolvedTitle, `
        <div class="verdict"><div class="verdict-body"><div class="lb">归因判定</div><div class="tx"><span class="pill ${badgeCls}">${esc(conclText)}</span> <span style="margin-left:6px">${esc(bizSanitizeText(res.summary_text))}</span></div></div></div>
        <div class="grid g3">
          ${moneyKpiBox("本期净销售", res.current_cents, curPeriodSub, "", "b")}
          ${moneyKpiBox("基期净销售", res.baseline_cents, basePeriodSub, "", "n")}
          ${moneyKpiBox("变动额 / 幅度", res.delta_cents, res.change_pct != null ? `${res.change_pct}%` : "基期为0", res.delta_cents < 0 ? "neg" : "pos", res.delta_cents < 0 ? "r" : "g")}
        </div>
        <div class="attr-cols">
          <div><h4 style="margin-bottom:8px">已核实业务事实</h4>${factsHtml}</div>
          <div><h4 style="margin-bottom:8px">待进一步核实的原因</h4><ul style="padding-left:18px;line-height:1.9">${causesHtml}</ul></div>
        </div>
      `);
    } catch (err) {
      if (!isDrawerStillMine()) return;
      openDrawer("归因加载失败", `<p class="neg">${esc(err.message)}</p>`);
    }
  }

  function mountOverviewCharts(env, skipSideLoad) {
    if (env.availability.status === "locked") return;
    const d = env.data;
    if (d.mode === "header_only" || d.mode === "partial_scope") return;

    const k = d.kpi || {};
    const distRate = d.distribution_summary && d.distribution_summary.distribution_rate != null
      ? Number(d.distribution_summary.distribution_rate) * 100
      : null;
    if ($("ov-gauge")) {
      C.gauge($("ov-gauge"), {
        value: distRate,
        unit: "%",
        label: distributionGrade(distRate).label,
        height: 175,
      });
    }

    const lc = d.lifecycle_summary || {};
    if ($("ov-life-donut")) {
      C.donut($("ov-life-donut"), {
        rows: [
          { label: "新开店", value: lc.new || 0, color: "#0ea5e9" },
          { label: "活跃店", value: lc.active || 0, color: "#16a34a" },
          { label: "沉默预警", value: lc.silent || 0, color: "#ea580c" },
          { label: "流失预警", value: lc.churn_risk || 0, color: "#e11d48" },
          { label: "从未下单", value: lc.never_ordered || 0, color: "#94a3b8" },
        ],
        centerTitle: "监控终端",
        height: 185,
        emptyText: "暂无终端生命周期数据",
      });
    }

    const rows = (d.route_distribution || []).slice(0, 10).map((r) => ({ label: r.name, value: r.net_sales_cents }));
    const ovRetMiss = k.return_coverage_status && k.return_coverage_status !== "complete";
    if ($("ov-route")) {
      C.hbar($("ov-route"), { rows, emptyText: ovRetMiss ? "缺售后资料覆盖，净销售排行待核" : "暂无维度或门店销售记录" });
    }

    if ($("ov-sankey")) {
      const gross = k.gross_sales_cents != null ? Number(k.gross_sales_cents) : null;
      const net = k.net_sales_cents != null ? Number(k.net_sales_cents) : null;
      const ret = k.returns_cents != null ? Number(k.returns_cents) : null;
      if (ovRetMiss || gross == null || net == null || ret == null) {
        C.sankey($("ov-sankey"), {
          nodes: [],
          links: [],
          emptyText: ovRetMiss ? "缺售后资料覆盖，营收流向待核" : "暂无可核实营收流向数据",
        });
      } else if (gross <= 0 || net <= 0 || ret < 0 || Math.abs(net + ret - gross) > 1) {
        const wfFallback = [
          { label: "退前毛销", value: gross, total: true },
          { label: "销退冲减", value: -Math.abs(ret) },
          { label: "期间净销", value: net, total: true },
        ];
        C.waterfall($("ov-sankey"), { rows: wfFallback, height: 300 });
      } else {
        const gp1 = k.gross_profit_one_cents;
        const covSales = Number(k.covered_sales_cents || 0);
        const confCost = Number(k.confirmed_cost_cents || 0);
        const missRev = Number(k.missing_cost_revenue_cents || 0);
        const useCostFlow = canSeeDemoFinance() && gp1 != null && Number(k.covered_cost_rows || 0) > 0 && covSales > 0;
        if (useCostFlow) {
          const gp1Num = Number(gp1);
          const costConserves =
            gp1Num >= 0 &&
            confCost >= 0 &&
            Math.abs(gp1Num + confCost + missRev - net) <= 1;
          if (!costConserves) {
            const wfRows = [
              { label: "退前毛销", value: gross, total: true },
              { label: "已核成本", value: -confCost },
              { label: "已核毛利一", value: gp1Num, total: true },
            ];
            if (ret > 0) {
              wfRows.splice(1, 0, { label: "销退冲减", value: -ret });
            }
            if (missRev) wfRows.splice(wfRows.length - 2, 0, { label: "剔除成本待核净额", value: -missRev });
            C.waterfall($("ov-sankey"), { rows: wfRows, height: 300 });
          } else {
            const root = missRev < 0 ? "已核范围净销" : "期间净销售";
            const nodes = [{ name: root }];
            const links = [];
            if (confCost > 0) {
              nodes.push({ name: "已核销售成本" });
              links.push({ source: root, target: "已核销售成本", value: confCost });
            }
            if (gp1Num > 0) {
              nodes.push({ name: "已核毛利一" });
              links.push({ source: root, target: "已核毛利一", value: gp1Num });
            }
            if (missRev > 0) {
              nodes.push({ name: "缺成本待核销售" });
              links.push({ source: root, target: "缺成本待核销售", value: missRev });
            }
            C.sankey($("ov-sankey"), {
              nodes,
              links,
              rootName: root,
              rootValue: missRev < 0 ? covSales : net,
              height: 300,
              emptyText: "暂无营收流向数据",
            });
          }
        } else {
          const restLabel =
            d.distribution_mode === "dimension" || d.distribution_mode === "order_route"
              ? "其余区域 / 线路"
              : "其余门店长尾";
          const reserved = new Set(["退前毛销售", "期间净销售", "销退冲减", restLabel]);
          const allDist = d.route_distribution || [];
          const hasNegRow = allDist.some((r) => Number(r.net_sales_cents || 0) < 0);
          const allDistSum = allDist.reduce((acc, r) => acc + Number(r.net_sales_cents || 0), 0);
          const top5 = allDist.filter((r) => Number(r.net_sales_cents || 0) > 0).slice(0, 5);
          const topSum = top5.reduce((acc, r) => acc + Number(r.net_sales_cents || 0), 0);
          const rest = net - topSum;
          if (hasNegRow || allDistSum > net + 1 || topSum > net + 1 || rest < -1) {
            C.sankey($("ov-sankey"), {
              nodes: [],
              links: [],
              emptyText: "当前维度存在共管重叠或负值项，口径不守恒，请查看左侧排行与财务瀑布桥",
            });
          } else {
            const nodes = [{ name: "退前毛销售" }, { name: "期间净销售" }];
            const links = [{ source: "退前毛销售", target: "期间净销售", value: net }];
            if (ret > 0) {
              nodes.push({ name: "销退冲减" });
              links.push({ source: "退前毛销售", target: "销退冲减", value: ret });
            }
            top5.forEach((r, idx) => {
              const val = Number(r.net_sales_cents || 0);
              const baseNm = String(r.name || `节点${idx + 1}`).trim();
              let nm = baseNm;
              let suf = 2;
              while (reserved.has(nm)) {
                nm = `${baseNm}#${suf}`;
                suf += 1;
              }
              reserved.add(nm);
              nodes.push({ name: nm });
              links.push({ source: "期间净销售", target: nm, value: val });
            });
            if (rest > 0) {
              nodes.push({ name: restLabel });
              links.push({ source: "期间净销售", target: restLabel, value: rest });
            }
            C.sankey($("ov-sankey"), {
              nodes,
              links,
              rootName: "退前毛销售",
              rootValue: gross,
              height: 330,
              emptyText: "暂无营收流向数据",
            });
          }
        }
      }
    }

    if (!skipSideLoad) {
      const attrBtn = $("btn-ov-attr");
      if (attrBtn) attrBtn.addEventListener("click", () => openAttributionDrawer(""));
      document.querySelectorAll("[data-goto]").forEach((el) => {
        el.addEventListener("click", (ev) => {
          ev.stopPropagation();
          goTab(el.dataset.goto);
        });
      });
      document.querySelectorAll("[data-toggle-alert]").forEach((hdr) => {
        hdr.addEventListener("click", () => {
          if (hdr.parentNode) hdr.parentNode.classList.toggle("open");
        });
      });
      loadOverviewAlertRadar(d);
    }
  }

  function updateAlertRadarNavBadge(cnt) {
    state.alertRadarCount = Number(cnt || 0);
    if (global.SMBAIAdvisor && typeof global.SMBAIAdvisor.syncAlertBadge === "function") {
      global.SMBAIAdvisor.syncAlertBadge(state.alertRadarCount);
    }
    if (typeof document.querySelector !== "function") return;
    const btn = document.querySelector('#ck-nav button[data-tab="alerts"]');
    if (!btn) return;
    const oldDot = btn.querySelector(".dot");
    if (state.alertRadarCount > 0) {
      if (oldDot) {
        oldDot.textContent = String(state.alertRadarCount);
      } else {
        const dot = document.createElement("span");
        dot.className = "dot danger";
        dot.textContent = String(state.alertRadarCount);
        btn.appendChild(dot);
      }
    } else if (oldDot) {
      oldDot.remove();
    }
  }

  function renderCompactOverviewAlertHtml(a, canAction) {
    const sevCls = a.severity === "critical" ? "sev-critical" : a.severity === "high" ? "sev-high" : "sev-medium";
    const sevPillCls = a.severity === "critical" ? "p-r" : a.severity === "high" ? "p-o" : "p-b";
    const sevTxt = a.severity === "critical" ? "高危" : a.severity === "high" ? "重点" : "关注";
    const amtHtml =
      a.impact_cents != null
        ? `<span class="ov-al-amt ${a.severity === "medium" ? "warn" : ""}" title="精确原值：${esc(C.fmtYuan(a.impact_cents))}">${esc(fmtMoneyText(a.impact_cents))}</span>`
        : a.unsellable_qty != null
          ? `<span class="ov-al-amt warn">${esc(a.unsellable_qty)} 件</span>`
          : "";
    const disp = a.disposition || (a.action_status ? { action: a.action_status, note: a.action_note } : null);
    const dispBadge =
      disp && disp.action === "follow_up"
        ? `<span class="pill p-g">已登记${disp.assignee ? ` · ${esc(disp.assignee)}` : ""}</span>`
        : "";
    const docPart = a.doc_no && a.detail_url ? `原单 ${docLinkHtml(a.doc_no, a.detail_url, "sales_order")}` : "";
    const metaParts = [a.category_label || a.category, a.route_name, a.owner_hint].filter(Boolean);
    const opsHtml = canAction
      ? `
        <button type="button" class="ar-btn primary" data-ar-act="follow_up" data-ar-key="${esc(a.alert_key)}">${disp && disp.action === "follow_up" ? "更新跟进" : "登记跟进"}</button>
        <button type="button" class="ar-btn ok" data-ar-act="resolved" data-ar-key="${esc(a.alert_key)}">已处理</button>
      `
      : "";
    const gotoHtml = a.target_tab
      ? `<button type="button" class="ar-btn" data-goto="${esc(a.target_tab)}">去${esc(bizTabTitle(a.target_tab))} →</button>`
      : "";

    return `
      <div class="ov-al-item ${sevCls}">
        <div class="ov-al-top">
          <div class="ov-al-head">
            <span class="pill ${sevPillCls}">${sevTxt}</span>
            <span class="ov-al-title">${esc(a.title)}</span>
            ${dispBadge}
          </div>
          ${amtHtml}
        </div>
        <div class="ov-al-desc">${esc(a.suggested_action || a.derivation_note || "")}</div>
        <div class="ov-al-foot">
          <div class="ov-al-meta">
            ${metaParts.map((m) => `<span>${esc(m)}</span>`).join("<span>·</span>")}
            ${docPart ? `<span>·</span><span>${docPart}</span>` : ""}
          </div>
          <div class="ov-al-ops">${opsHtml}${gotoHtml}</div>
        </div>
      </div>
    `;
  }

  function renderOverviewActionBoard(alertData, v2Data) {
    const slot = $("ov-action-board-slot");
    if (!slot) return;
    const sum = (alertData && alertData.summary) || {};
    const active = (alertData && alertData.active_alerts) || [];
    const v2Items = (v2Data && Array.isArray(v2Data.items) && v2Data.items) || [];
    const followUps = active.filter(
      (a) => (a.disposition && a.disposition.action === "follow_up") || a.action_status === "follow_up",
    );
    const handledCnt = Number(sum.handled_count || 0) + followUps.length;
    const activeCnt = Number(sum.active_count || active.length || 0);
    const v2Cnt = v2Items.length;

    const vLevelMap = {
      A_direct_erp_doc: { txt: "A级 · 原单直证", cls: "p-r" },
      B_indirect_observation: { txt: "B级 · 经营佐证", cls: "p-o" },
      C_owner_report: { txt: "C级 · 回执核验", cls: "p-b" },
    };

    const taskCards = [];
    followUps.slice(0, 2).forEach((f) => {
      const disp = f.disposition || { note: f.action_note };
      taskCards.push(`
        <div class="act-card">
          <div class="act-card-top">
            <span class="pill p-g">已登记</span>
            <div class="act-card-title" title="${esc(f.title)}">${esc(f.title)}</div>
            ${f.impact_cents != null ? `<span class="pill p-r">${esc(fmtMoneyText(f.impact_cents))}</span>` : ""}
          </div>
          <div class="act-card-desc">${esc(disp.note || f.suggested_action || "已登记，待联系责任人")}</div>
          <div class="act-card-meta">
            <span>责任人：${esc(disp.assignee || f.owner_hint || "待指定")}</span>
            <button type="button" class="ar-btn" data-goto="${esc(f.target_tab || "alerts")}">核查进展 →</button>
          </div>
          <div class="act-prog"><i style="width:65%"></i></div>
        </div>
      `);
    });

    v2Items.slice(0, Math.max(2, 4 - taskCards.length)).forEach((it) => {
      const lv = vLevelMap[it.verification_level] || { txt: "待核验", cls: "p-b" };
      const ttl = it.title || it.signal_title || "经营待办任务";
      const amtStr = it.amount_cents != null ? fmtMoneyText(it.amount_cents) : "";
      taskCards.push(`
        <div class="act-card">
          <div class="act-card-top">
            <span class="pill ${lv.cls}">${esc(lv.txt)}</span>
            <div class="act-card-title" title="${esc(ttl)}">${esc(ttl)}</div>
            ${amtStr ? `<span class="pill p-o">${esc(amtStr)}</span>` : ""}
          </div>
          <div class="act-card-desc">${esc(it.detail || it.signal_detail || "由确定性规则检出，待确认处置")}</div>
          <div class="act-card-meta">
            <span>截止：${esc(it.due_date || "本周内")}</span>
            <a class="doc-link" href="${esc(API.withDemo("/v2"))}">打开核验闭环 →</a>
          </div>
          <div class="act-prog"><i style="width:35%"></i></div>
        </div>
      `);
    });

    if (taskCards.length < 4 && active.length) {
      active
        .filter((a) => !((a.disposition && a.disposition.action === "follow_up") || a.action_status === "follow_up"))
        .slice(0, 4 - taskCards.length)
        .forEach((a) => {
          taskCards.push(`
            <div class="act-card">
              <div class="act-card-top">
                <span class="pill p-b">待登记</span>
                <div class="act-card-title" title="${esc(a.title)}">${esc(a.title)}</div>
                ${a.impact_cents != null ? `<span class="pill p-r">${esc(fmtMoneyText(a.impact_cents))}</span>` : ""}
              </div>
              <div class="act-card-desc">${esc(a.suggested_action || "点左侧「登记跟进」即可纳入今日行动追踪")}</div>
              <div class="act-card-meta">
                <span>建议责任人：${esc(a.owner_hint || "业务主管")}</span>
                <button type="button" class="ar-btn" data-goto="${esc(a.target_tab || "alerts")}">前往核查 →</button>
              </div>
              <div class="act-prog"><i style="width:18%"></i></div>
            </div>
          `);
        });
    }

    const showFinUi = canSeeFinanceUi();
    const actFootCopy = showFinUi
      ? `<span>含 <b>三因子毛利瀑布</b>、价格倒挂扫描与 6 项资金安全带</span>`
      : `<span>含 <b>今日要办核验闭环</b>、临期清库与主数据健康体检</span>`;
    slot.innerHTML = `
      <div class="battle-hd">
        <div>
          <div class="battle-title">今日要办与行动追踪</div>
          <div class="battle-sub">预警登记与核验待办分开记录</div>
        </div>
        <a class="btn-ghost btn-sm" href="${esc(API.withDemo("/v2"))}">完整闭环 →</a>
      </div>
      <div class="act-kpi-grid">
        <div class="act-mini grn"><div class="v">${handledCnt}</div><div class="k">登记 / 已处置</div></div>
        <div class="act-mini red"><div class="v">${activeCnt}</div><div class="k">待处置预警</div></div>
        <div class="act-mini"><div class="v">${v2Cnt}</div><div class="k">今日待办</div></div>
        <div class="act-mini org"><div class="v">${sum.critical_count || 0}</div><div class="k">其中高危预警</div></div>
      </div>
      <div class="act-list">
        ${taskCards.join("") || '<div class="sub" style="padding:18px 8px;text-align:center">✅ 当前暂无积压待办，可在左侧对新预警一键登记跟进。</div>'}
      </div>
      <div class="act-foot-cta">
        ${actFootCopy}
        <a class="doc-link" href="${esc(API.withDemo("/v2"))}">${showFinUi ? "打开业财核验工作台 →" : "打开经营待办工作台 →"}</a>
      </div>
    `;
    slot.querySelectorAll("[data-goto]").forEach((el) => {
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        goTab(el.dataset.goto);
      });
    });
  }

  function renderAlertCardHtml(a, canAction, isHandled) {
    const sevCls = a.severity === "critical" ? "sev-critical" : a.severity === "high" ? "sev-high" : "sev-medium";
    const sevPillCls = a.severity === "critical" ? "p-r" : a.severity === "high" ? "p-o" : "p-b";
    const sevTxt = a.severity === "critical" ? "高危红线" : a.severity === "high" ? "重点预警" : "经营关注";
    const impactHtml =
      a.impact_cents != null
        ? `<div class="ar-impact"><div class="ar-impact-lbl">${esc(a.impact_label || "预计影响")}</div><div class="ar-impact-val ${a.severity === "medium" ? "warn" : ""}" title="精确原值：${esc(C.fmtYuan(a.impact_cents))}">${esc(fmtMoneyText(a.impact_cents))}</div></div>`
        : a.unsellable_qty != null
          ? `<div class="ar-impact"><div class="ar-impact-lbl">${esc(a.impact_label || "预计滞留")}</div><div class="ar-impact-val warn">${esc(a.unsellable_qty)} 件</div></div>`
          : "";
    const disp = a.disposition || (a.action_status ? { action: a.action_status, note: a.action_note } : null);
    let dispBadge = "";
    if (disp && disp.action === "follow_up") {
      dispBadge = `<span class="pill p-g">已登记${disp.assignee ? ` · ${esc(disp.assignee)}` : ""}</span>`;
    } else if (disp && disp.action === "resolved") {
      dispBadge = `<span class="pill p-g">已处理${disp.updated_by ? ` · ${esc(disp.updated_by)}` : ""}</span>`;
    } else if (disp && disp.action === "dismissed") {
      dispBadge = `<span class="pill p-n">已忽略${disp.expires_at ? `（至 ${esc(disp.expires_at)}）` : ""}</span>`;
    }
    const dispNoteHtml =
      disp && disp.note
        ? `<div style="margin-top:6px;font-size:12px;color:var(--grn)"><b>跟进/处置备注：</b>${esc(disp.note)}</div>`
        : "";
    const docBtn =
      a.doc_no && a.detail_url
        ? `<span style="font-size:12.5px">原单：${docLinkHtml(a.doc_no, a.detail_url, "sales_order")}</span>`
        : "";
    const gotoBtn = a.target_tab
      ? `<button type="button" class="ar-btn" data-goto="${esc(a.target_tab)}">前往「${esc(bizTabTitle(a.target_tab))}」→</button>`
      : "";
    const deepAskBtn =
      a.category === "core_customer_drop" && a.entity_name
        ? `<button type="button" class="ar-btn primary" data-ar-ask="${esc(`请对门店「${a.entity_name}」做四层增长排查，判断是假流失、压货消化还是业务员高应收主动控供？`)}">参谋深度排查</button>`
        : "";
    const gd = a.growth_diagnosis && typeof a.growth_diagnosis === "object" ? a.growth_diagnosis : null;
    const v31 = gd && gd.local_model_v3_1 && typeof gd.local_model_v3_1 === "object" ? gd.local_model_v3_1 : null;
    const diagHtml = gd
      ? `
        <div class="ar-diag">
          <div class="ar-diag-hd">
            <span class="ar-diag-tag">${esc(gd.problem_label || "四层排噪与机制初判")}</span>
            <span class="pill ${gd.noise_detected ? "p-o" : "p-g"}">${gd.noise_detected ? "检出大盘/噪声需复核" : "基线平稳"}</span>
            ${gd.policy_version ? `<span class="ar-diag-ver">规则 v${esc(gd.policy_version)}</span>` : ""}
            ${v31 && v31.source === "local_model" ? `<span class="pill p-b">本地模型 V3.1 · ${esc(v31.verdict_label_zh || v31.label || "")}</span>` : ""}
          </div>
          <div class="ar-diag-main"><b>初判结论：</b>${esc(gd.primary_conclusion || "待核")}</div>
          <div class="ar-diag-row"><span><b>竞争解释：</b>${esc(gd.strongest_alternative || "—")}</span><span><b>优先验证：</b>${esc(gd.priority_action || "—")}</span></div>
          ${v31 && v31.source === "local_model" && v31.diagnosis_reason ? `<div class="ar-diag-blind"><b>本地 V3.1 分诊依据：</b>${esc(v31.diagnosis_reason)}</div>` : ""}
          ${gd.dual_path_summary ? `<div class="ar-diag-dual"><div><b>保现金防守：</b>${esc(gd.dual_path_summary.defense || "")}</div><div><b>抢增长进攻：</b>${esc(gd.dual_path_summary.offense || "")}</div></div>` : ""}
          ${gd.blindspot_hint ? `<div class="ar-diag-blind"><b>缺失盲区：</b>${esc(gd.blindspot_hint)}</div>` : ""}
        </div>
      `
      : "";

    let opsHtml = "";
    if (canAction) {
      if (isHandled) {
        opsHtml = `<button type="button" class="ar-btn" data-ar-act="reopen" data-ar-key="${esc(a.alert_key)}">撤销恢复为待处理</button>`;
      } else {
        const wlBtn = a.can_whitelist
          ? `<button type="button" class="ar-btn mute" data-ar-act="whitelist_customer" data-ar-key="${esc(a.alert_key)}" title="永久不再将该内部/测试/非终端账号列为预警">非终端加白名单</button>`
          : "";
        opsHtml = `
          <button type="button" class="ar-btn primary" data-ar-act="follow_up" data-ar-key="${esc(a.alert_key)}">${disp && disp.action === "follow_up" ? "更新跟进" : "登记跟进"}</button>
          <button type="button" class="ar-btn ok" data-ar-act="resolved" data-ar-key="${esc(a.alert_key)}">已处理</button>
          <button type="button" class="ar-btn mute" data-ar-act="dismissed" data-ar-key="${esc(a.alert_key)}">忽略30天</button>
          ${wlBtn}
        `;
      }
    }

    return `
      <div class="ar-card ${sevCls}">
        <div class="ar-card-top">
          <div class="ar-badges">
            <span class="pill ${sevPillCls}">${sevTxt}</span>
            <span class="pill p-b">${esc(a.category_label || a.category)}</span>
            ${a.route_name ? `<span class="pill p-n">${esc(a.route_name)}</span>` : ""}
            ${a.owner_hint ? `<span class="sub" style="font-size:11.5px">责任人参考：${esc(a.owner_hint)}</span>` : ""}
            ${dispBadge}
          </div>
          ${impactHtml}
        </div>
        <div class="ar-title">${esc(a.title)}</div>
        <div class="ar-derive"><b>数据核算依据：</b>${esc(a.derivation_note)}</div>
        ${diagHtml}
        ${a.suggested_action ? `<div class="ar-suggest"><b>建议动作：</b>${esc(a.suggested_action)}</div>` : ""}
        ${dispNoteHtml}
        <div class="ar-foot">
          <div class="ar-links">${docBtn}${deepAskBtn}${gotoBtn}</div>
          <div class="ar-ops">${opsHtml}</div>
        </div>
      </div>
    `;
  }

  function openFollowUpDrawer(alertObj, onDone) {
    openDrawer(
      "登记跟进预警",
      `
        <div class="verdict"><div class="verdict-body"><div class="lb">${esc(alertObj.category_label || "经营预警")}</div><div class="tx">${esc(alertObj.title)}</div></div></div>
        <div class="card" style="margin-top:12px">
          <div style="display:flex;flex-direction:column;gap:10px">
            <label style="font-size:13px;font-weight:600">跟进责任人（仅本地登记，不通知对方，不新建核验任务）
              <input type="text" id="ar-fu-assignee" value="${esc(alertObj.owner_hint || "")}" placeholder="如：王业务 / 仓管主管" style="width:100%;margin-top:5px">
            </label>
            <label style="font-size:13px;font-weight:600">跟进要求与核查备注（可选）
              <textarea id="ar-fu-note" rows="3" placeholder="例如：今天下午回访核实是否切竞品或缺货，周四前反馈" style="width:100%;margin-top:5px;font-family:inherit"></textarea>
            </label>
            <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:4px">
              <button type="button" class="btn-ghost btn-sm" id="ar-fu-cancel">取消</button>
              <button type="button" class="btn-primary btn-sm" id="ar-fu-submit">✅ 保存跟进登记</button>
            </div>
          </div>
        </div>
      `,
    );
    const cancelBtn = $("ar-fu-cancel");
    if (cancelBtn) cancelBtn.addEventListener("click", closeDrawer);
    const submitBtn = $("ar-fu-submit");
    if (submitBtn) {
      submitBtn.addEventListener("click", async () => {
        submitBtn.disabled = true;
        try {
          await API.post("/api/workbench/alerts/action", {
            alert_key: alertObj.alert_key,
            action: "follow_up",
            entity_type: alertObj.entity_type || "",
            entity_key: alertObj.entity_key || "",
            assignee: ($("ar-fu-assignee") && $("ar-fu-assignee").value) || "",
            note: ($("ar-fu-note") && $("ar-fu-note").value) || "",
            as_of_date: (state.alertRadarData && state.alertRadarData.as_of_date) || undefined,
          });
          closeDrawer();
          if (typeof onDone === "function") await onDone();
        } catch (err) {
          submitBtn.disabled = false;
          openDrawer("登记失败", `<p class="neg">${esc(err && err.message ? err.message : String(err))}</p>`);
        }
      });
    }
  }

  function openDismissDrawer(alertObj, onDone) {
    openDrawer(
      "暂缓预警并沉淀自学习反馈",
      `
        <div class="verdict"><div class="verdict-body"><div class="lb">${esc(alertObj.category_label || "经营预警")}</div><div class="tx">${esc(alertObj.title)}</div></div></div>
        <div class="card" style="margin-top:12px">
          <div style="display:flex;flex-direction:column;gap:10px">
            <label style="font-size:13px;font-weight:600">实际现场卡点（可选，填写后自动按「改判」沉淀进自学习回测）
              <input type="text" id="ar-dis-stage" maxlength="80" placeholder="如：市政修路封门 / 门店装修歇业 / 老板月底集中拿货" style="width:100%;margin-top:5px">
            </label>
            <label style="font-size:13px;font-weight:600">核实说明（可选，系统自动脱敏）
              <textarea id="ar-dis-note" rows="3" maxlength="240" placeholder="简述一线核实到的真实情况，便于每周回测降低误报" style="width:100%;margin-top:5px;font-family:inherit"></textarea>
            </label>
            <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:4px">
              <button type="button" class="btn-ghost btn-sm" id="ar-dis-cancel">取消</button>
              <button type="button" class="btn-primary btn-sm" id="ar-dis-submit">确认忽略30天并沉淀反馈</button>
            </div>
          </div>
        </div>
      `,
    );
    const cancelBtn = $("ar-dis-cancel");
    if (cancelBtn) cancelBtn.addEventListener("click", closeDrawer);
    const submitBtn = $("ar-dis-submit");
    if (submitBtn) {
      submitBtn.addEventListener("click", async () => {
        submitBtn.disabled = true;
        try {
          await API.post("/api/workbench/alerts/action", {
            alert_key: alertObj.alert_key,
            action: "dismissed",
            entity_type: alertObj.entity_type || "",
            entity_key: alertObj.entity_key || "",
            note: ($("ar-dis-note") && $("ar-dis-note").value) || "",
            reclassify_stage: ($("ar-dis-stage") && $("ar-dis-stage").value) || "",
            suppress_days: 30,
            as_of_date: (state.alertRadarData && state.alertRadarData.as_of_date) || undefined,
          });
          closeDrawer();
          if (typeof onDone === "function") await onDone();
        } catch (err) {
          submitBtn.disabled = false;
          openDrawer("操作失败", `<p class="neg">${esc(err && err.message ? err.message : String(err))}</p>`);
        }
      });
    }
  }

  function bindAlertRadarActions(container, alertPool, onRefresh) {
    if (!container) return;
    const byKey = new Map();
    (alertPool || []).forEach((a) => byKey.set(a.alert_key, a));

    container.querySelectorAll("[data-goto]").forEach((el) => {
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        goTab(el.dataset.goto);
      });
    });

    container.querySelectorAll("button[data-ar-ask]").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        const prompt = btn.dataset.arAsk || "";
        if (prompt && global.SMBAIAdvisor && typeof global.SMBAIAdvisor.ask === "function") {
          global.SMBAIAdvisor.ask(prompt, "growth_meta_diagnosis");
        }
      });
    });

    container.querySelectorAll("button[data-ar-act]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const act = btn.dataset.arAct;
        const akey = btn.dataset.arKey;
        const alertObj = byKey.get(akey);
        if (!alertObj) return;
        if (act === "follow_up") {
          openFollowUpDrawer(alertObj, onRefresh);
          return;
        }
        if (act === "dismissed" && alertObj.category === "core_customer_drop") {
          openDismissDrawer(alertObj, onRefresh);
          return;
        }
        if (
          act === "whitelist_customer" &&
          typeof global.confirm === "function" &&
          !global.confirm(
            `确认将「${alertObj.entity_name}」加入白名单吗？\n加入后该账号将被视为内部/非终端账号，永久不再出现在掉单预警与沉默门店清单中。`,
          )
        ) {
          return;
        }
        btn.disabled = true;
        try {
          await API.post("/api/workbench/alerts/action", {
            alert_key: alertObj.alert_key,
            action: act,
            entity_type: alertObj.entity_type || "",
            entity_key: alertObj.entity_key || "",
            suppress_days: 30,
            as_of_date: (state.alertRadarData && state.alertRadarData.as_of_date) || undefined,
          });
          if (typeof onRefresh === "function") await onRefresh();
        } catch (err) {
          btn.disabled = false;
          openDrawer("操作失败", `<p class="neg">${esc(err && err.message ? err.message : String(err))}</p>`);
        }
      });
    });
  }

  function paintOverviewAlertSlot(data, overviewData) {
    const slot = $("ov-alert-radar-slot");
    if (!slot || !data) return;
    const sum = data.summary || {};
    const active = data.active_alerts || [];
    const critCnt = active.filter((x) => x.severity === "critical").length;
    const highCnt = active.filter((x) => x.severity === "high").length;
    const medCnt = active.filter((x) => x.severity === "medium").length;

    const sev = state.ovAlertSev || "all";
    const filtered = sev === "all" ? active : active.filter((x) => x.severity === sev);
    const shown = filtered.slice(0, 4);
    const canAct = Boolean(data.can_action || global.__SMB_OFFLINE_STANDALONE__);

    const briefEl = $("ov-brief-text");
    if (briefEl && overviewData) {
      briefEl.innerHTML = buildMorningBriefHtml(overviewData, sum);
    }

    const tabsHtml = `
      <div class="battle-tabs" role="tablist" aria-label="预警级别筛选">
        <button type="button" class="battle-tab${sev === "all" ? " on" : ""}" data-ov-sev="all">全部 ${active.length}</button>
        <button type="button" class="battle-tab${sev === "critical" ? " on" : ""}" data-ov-sev="critical">高危 ${critCnt}</button>
        <button type="button" class="battle-tab${sev === "high" ? " on" : ""}" data-ov-sev="high">重点 ${highCnt}</button>
        <button type="button" class="battle-tab${sev === "medium" ? " on" : ""}" data-ov-sev="medium">关注 ${medCnt}</button>
      </div>
    `;

    const bodyHtml = shown.length
      ? `<div class="ov-al-list">${shown.map((a) => renderCompactOverviewAlertHtml(a, canAct)).join("")}</div>`
      : `<div class="sub" style="padding:26px 10px;text-align:center">✅ 当前筛选下暂无待处置高价值异常预警。</div>`;

    const moreFoot =
      filtered.length > shown.length
        ? `<div style="display:flex;justify-content:space-between;align-items:center;padding-top:4px;font-size:12px;color:var(--muted)"><span>当前展示影响最大的前 ${shown.length} 项（共 ${filtered.length} 项）</span><button type="button" class="ar-btn primary" data-goto="alerts">查看全部 ${active.length} 项预警 →</button></div>`
        : "";

    const battleSub = canSeeFinanceUi()
      ? "按利润流失 / 压货损失 / 倒挂亏损自动排序 · 点按钮直接处置"
      : "按动销异动 / 门店掉单 / 效期风险自动排序 · 点按钮直接处置";
    slot.innerHTML = `
      <div class="battle-hd">
        <div>
          <div class="battle-title">预警中心 <span class="pill p-r">${sum.active_count || 0} 待处置</span></div>
          <div class="battle-sub">${battleSub}</div>
        </div>
        ${tabsHtml}
      </div>
      ${bodyHtml}
      ${moreFoot}
    `;

    slot.querySelectorAll("button[data-ov-sev]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.ovAlertSev = btn.dataset.ovSev || "all";
        paintOverviewAlertSlot(data, overviewData);
      });
    });
    bindAlertRadarActions(slot, shown, () => loadOverviewAlertRadar(overviewData));
  }

  let overviewAlertSeq = 0;

  async function loadOverviewAlertRadar(overviewData) {
    const slot = $("ov-alert-radar-slot");
    if (!slot) return;
    const mySeq = ++overviewAlertSeq;
    try {
      let alertErr = null;
      const [alertRes, v2Res] = await Promise.all([
        API.get("/api/workbench/alerts", demoRoleParams(state.filters)).catch((e) => {
          alertErr = e;
          return null;
        }),
        API.get("/api/v2/today-actions", demoRoleParams({})).catch(() => null),
      ]);
      if (mySeq !== overviewAlertSeq || state.activeTab !== "overview") return;
      if (alertRes) {
        state.alertRadarData = alertRes;
        state.alertLastLoadedAt = new Date().toLocaleTimeString("zh-CN", {
          hour: "2-digit",
          minute: "2-digit",
        });
        updateAlertRadarNavBadge((alertRes.summary && alertRes.summary.active_count) || 0);
        paintOverviewAlertSlot(alertRes, overviewData);
      } else {
        const st = alertErr && alertErr.status ? Number(alertErr.status) : 0;
        if (st === 404 || st === 501) {
          slot.innerHTML =
            '<div class="battle-hd"><div class="battle-title">预警中心</div></div>' +
            '<div class="sub">当前模式暂未启用预警接口</div>';
        } else if (st === 401 || st === 403) {
          slot.innerHTML =
            '<div class="battle-hd"><div class="battle-title">预警中心</div></div>' +
            '<div class="sub">当前岗位或会话无权访问预警接口</div>';
        } else {
          const lastNote = state.alertLastLoadedAt
            ? `（上次成功于 ${esc(state.alertLastLoadedAt)}）`
            : "";
          const errDetail = alertErr && alertErr.message ? `：${esc(alertErr.message)}` : "";
          slot.innerHTML =
            '<div class="battle-hd"><div class="battle-title">预警中心</div>' +
            '<button type="button" class="tb-btn" id="btn-ov-alert-retry">重试</button></div>' +
            `<div class="sub">预警接口暂时不可用（HTTP ${st || "网络异常"}）${errDetail}${lastNote}</div>`;
          const retryBtn = $("btn-ov-alert-retry");
          if (retryBtn) {
            retryBtn.addEventListener("click", () => loadOverviewAlertRadar(overviewData));
          }
        }
      }
      state.v2TodayActions = v2Res;
      renderOverviewActionBoard(alertRes, v2Res);
    } catch (_err) {
      if (mySeq !== overviewAlertSeq || state.activeTab !== "overview") return;
      if (slot) slot.innerHTML = "";
    }
  }

  function giftMarginHtml(gift) {
    const rows = gift.orders.map((r) => `<tr>
      <td>${esc(r.business_date)}</td><td>${docLinkHtml(r.doc_no, r.detail_url, "sales_order")}</td>
      ${clipCell(r.customer_name || "名称待核")}<td>${C.fmtYuan(r.sales_cents)}</td>
      <td>${C.fmtYuan(r.paid_cost_cents)}</td><td>${C.fmtYuan(r.gift_cost_cents)}</td>
      <td class="neg">${C.fmtYuan(r.margin_cents)}</td></tr>`).join("");
    const pages = Math.ceil(gift.order_count / gift.page_size);
    const pager = pages > 1 || gift.page > 1 ? `<div class="ar-badges" style="justify-content:flex-end;margin-top:10px">
      <button type="button" class="ar-btn" data-gift-page="${gift.page - 1}" ${gift.page <= 1 ? "disabled" : ""}>上一页</button>
      <span class="sub">${esc(gift.page)} / ${pages}</span>
      <button type="button" class="ar-btn" data-gift-page="${gift.page + 1}" ${gift.page >= pages ? "disabled" : ""}>下一页</button></div>` : "";
    return `<details class="ar-card" id="ar-gift-margin">
      <summary class="ar-card-top" style="cursor:pointer;align-items:center">
        <span class="pill p-b">整单毛利</span>
        <span style="flex:1 1 340px"><b class="ar-title">${esc(gift.order_count)} 张单，售价都不低于成本，算上赠品后毛利为负</b>
        <span class="sub" style="display:block;margin-top:4px">${esc(gift.customer_count)} 户客户 · 所售商品毛利 ${C.fmtYuan(gift.paid_margin_cents)} − 赠品成本 ${C.fmtYuan(gift.gift_cost_cents)}</span></span>
        <span class="ar-impact"><span class="ar-impact-lbl">含赠商品毛利</span><br><b class="ar-impact-val">${C.fmtYuan(gift.margin_cents)}</b></span>
        <span class="ar-btn primary">查看原单</span>
      </summary>
      <p class="sub">按整张销售单核算，仅含有价货和明确标记的赠品。退货另计，未抵厂家补贴，未扣配送等费用。赠品成本已计入毛利。</p>
      <div class="tw" style="max-height:48vh"><table class="sticky-col">
      <thead><tr><th>日期</th><th>原单号</th><th>客户</th><th>销售额</th><th>所售商品成本</th><th>赠品成本</th><th>含赠毛利</th></tr></thead>
      <tbody>${rows}</tbody></table></div>${pager}
    </details>`;
  }

  function renderAlertRadarPage(data) {
    const sum = data.summary || {};
    const th = data.thresholds_derived || {};
    const cd = th.core_customer_drop || {};
    const ne = th.near_expiry_unsellable || {};
    const cats = data.categories || [];
    const active = data.active_alerts || [];
    const handled = data.handled_alerts || [];
    const showingHandled = state.alertRadarView === "handled";
    const gift = canSeeFinanceUi() && data.gift_margin;
    const showGift = gift && !showingHandled &&
      ["all", "price_inversion_margin_bleed"].includes(state.alertRadarCategory);
    const pool = showingHandled ? handled : active;
    const filtered =
      !showingHandled && state.alertRadarCategory !== "all"
        ? pool.filter((a) => a.category === state.alertRadarCategory)
        : pool;

    const breakdownParts = riskBreakdown(sum);
    const impactSub = breakdownParts.join(" · ") || "暂无可量化分项";
    const kpiHtml = `
      <div class="grid g4">
        ${kpiBox("待处置高价值预警", `${sum.active_count || 0}`, `其中高危红线 ${sum.critical_count || 0} 项`, (sum.critical_count || 0) > 0 ? "neg" : "", (sum.critical_count || 0) > 0 ? "r" : "o", { rawValHtml: `${esc(sum.active_count || 0)}<span class="unit">项</span>`, badgeText: `高危 ${sum.critical_count || 0}`, badgeCls: (sum.critical_count || 0) > 0 ? "p-r" : "p-g" })}
        ${kpiBox("风险分项", breakdownParts.length + " 类", impactSub, "", "r", { badgeText: "可能重叠", badgeCls: "p-r" })}
        ${kpiBox("已登记 / 已处置", `${sum.follow_up_count || 0} / ${sum.handled_count || 0}`, `已加入白名单账号 ${sum.whitelisted_customers_count || 0} 个`, "", "g", { badgeText: "处置进度", badgeCls: "p-g" })}
        ${kpiBox("企业自动复购周期", cd.company_median_reorder_days != null ? `${cd.company_median_reorder_days} 天` : "自动测算", `核心盘 ${cd.pareto_core_stores || 0}/${cd.total_active_stores || 0} 店 · 阈值 ${cd.overdue_gap_multiplier || 2}×${cd.policy_calibrated ? `（自学习 v${cd.policy_version}）` : ""} · 过滤畅销临期 ${ne.filtered_fast_movers || 0} 批`, "", "b", { badgeText: cd.policy_calibrated ? "自学习校准" : "自适应阈值", badgeCls: cd.policy_calibrated ? "p-g" : "p-b" })}
      </div>
    `;

    // 卡片即筛选：分类预警小卡（直接点击筛选下方清单）
    const cafCards = [
      `<button type="button" class="caf-card${!showingHandled && state.alertRadarCategory === "all" ? " on" : ""}" data-ar-cat="all"><span class="caf-k">全部待处置预警</span><span class="caf-v">${active.length} 项</span><span class="caf-s">按类别查看分项</span></button>`,
      ...cats.map((c) => {
        const imp = c.impact_cents;
        const onlyGift = gift && c.key === "price_inversion_margin_bleed" && !c.count;
        const count = onlyGift ? `${esc(gift.order_count)} 张单` : `${esc(c.count)} 项`;
        const hint = onlyGift ? "含赠毛利为负" : "点击查看明细";
        const toneCls = c.count >= 4 ? "c-red" : c.count >= 2 ? "c-org" : "c-yel";
        return `<button type="button" class="caf-card ${toneCls}${!showingHandled && state.alertRadarCategory === c.key ? " on" : ""}" data-ar-cat="${esc(c.key)}"><span class="caf-k">${esc(c.label)}</span><span class="caf-v">${count}</span><span class="caf-s">${imp > 0 ? `涉及 ${esc(fmtMoneyText(imp))}` : hint}</span></button>`;
      }),
      `<button type="button" class="caf-card c-grn${showingHandled ? " on" : ""}" data-ar-view="handled"><span class="caf-k">已处理 / 已忽略</span><span class="caf-v">${handled.length} 项</span><span class="caf-s">可随时撤销恢复</span></button>`,
    ].join("");

    const methodHtml = th.methodology_note
      ? `<details class="rc-raw-fold" style="margin:0 0 12px"><summary>查看自动阈值核算逻辑（非拍脑袋设参）</summary><div style="margin-top:8px;font-size:12.5px;color:var(--sub);line-height:1.65">${esc(th.methodology_note)}${Number(cd.excluded_internal_count || 0) > 0 ? ` 系统已自动剔除 <b>${cd.excluded_internal_count}</b> 个内部业务员/测试/白名单账号。` : ""}</div></details>`
      : "";

    const canAct = Boolean(data.can_action || global.__SMB_OFFLINE_STANDALONE__);
    const listHtml = filtered.length || showGift
      ? `<div class="ar-list">${showGift ? giftMarginHtml(gift) : ""}${filtered.map((a) => renderAlertCardHtml(a, canAct, showingHandled)).join("")}</div>`
      : `<div class="card" style="text-align:center;padding:28px;color:var(--sub)">${showingHandled ? "暂无已处理或已忽略的预警记录。" : "✅ 当前分类下暂无需要处理的异常预警。"}</div>`;

    return `
      ${sec("01", "经营预警雷达", "点击任意分类卡片立即筛选清单")}
      ${kpiHtml}
      ${sum.coverage_note ? `<p class="sub">${esc(sum.coverage_note)}</p>` : ""}
      <div class="caf-strip">${cafCards}</div>
      ${methodHtml}
      ${listHtml}
    `;
  }

  function mountAlertRadarPage(data) {
    const main = $("ck-main");
    if (!main) return;
    main.querySelectorAll("button[data-ar-cat]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.alertRadarView = "active";
        state.alertRadarCategory = btn.dataset.arCat || "all";
        main.innerHTML = renderAlertRadarPage(data);
        mountAlertRadarPage(data);
      });
    });
    const handledBtn = main.querySelector("button[data-ar-view='handled']");
    if (handledBtn) {
      handledBtn.addEventListener("click", () => {
        state.alertRadarView = "handled";
        main.innerHTML = renderAlertRadarPage(data);
        mountAlertRadarPage(data);
      });
    }
    main.querySelectorAll("button[data-gift-page]").forEach((btn) => {
      btn.addEventListener("click", () => loadActiveTab(Number(btn.dataset.giftPage)));
    });
    const allPool = [...(data.active_alerts || []), ...(data.handled_alerts || [])];
    bindAlertRadarActions(main, allPool, () => loadActiveTab());
  }

  function filterZeroHeatmapRows(rows) {
    const list = rows || [];
    if (!list.length) return [];
    const kept = list.filter((r) =>
      (r.values_cents || []).some((v) => v == null || Number(v) !== 0),
    );
    return kept.length ? kept : list;
  }

  function renderWeekly(env) {
    if (env.availability.status === "locked") return missBox("周度看板", env.availability);
    const d = env.data;
    const lk = d.latest_week_kpi || {};
    const weeks = d.weeks || [];
    const canSeeCost = canSeeDemoFinance();
    const hasGp = canSeeCost && weeks.some((w) => w.gross_profit_one_cents != null);
    const missingCostHint = canSeeCost && !hasGp && weeks.some((w) => w.gross_profit_one_cents !== undefined) ? " · 未接进价" : "";

    const wTable = `<div class="tw"><table class="sticky-col"><thead><tr><th>自然周</th><th>起止日期</th><th>天数</th><th>毛销售</th><th>销退</th><th>净销售额</th><th>日均净销</th><th>退货率</th><th>订单数</th><th>有单门店</th>${hasGp ? "<th>毛利一</th><th>毛利率</th>" : ""}</tr></thead><tbody>${weeks.map((w) => `<tr><td><b>${esc(w.week_label)}</b>${w.is_partial_week ? ' <span class="pill p-o">残周</span>' : ""}</td><td>${esc(w.week_start)}~${esc(w.week_end)}</td><td>${w.days_in_week}</td><td>${fmtYuanOrPending(w.gross_sales_cents)}</td><td>${fmtYuanOrPending(w.returns_cents)}</td><td><b>${fmtYuanOrPending(w.net_sales_cents)}</b></td><td>${fmtYuanOrPending(w.daily_avg_net_sales_cents)}</td><td>${fmtPct(w.return_rate_pct)}</td><td>${w.order_count}</td><td>${w.store_count}</td>${hasGp ? `<td>${w.gross_profit_one_cents != null ? C.fmtYuan(w.gross_profit_one_cents) : "—"}</td><td>${w.gross_margin_one_pct != null ? fmtPct(w.gross_margin_one_pct) : "—"}</td>` : ""}</tr>`).join("")}</tbody></table></div>`;

    const dimRows = d.dimension_week_matrix || [];
    const dimStreak = dimRows.filter((r) => r.consecutive_drop_weeks > 0).map((r) => `<span class="pill p-r">${esc(r.name)} 连续下滑 ${r.consecutive_drop_weeks} 周</span>`).join(" ");

    const qoqTxt = lk.qoq_daily_avg_pct != null ? `周环比 ${lk.qoq_daily_avg_pct > 0 ? "+" : ""}${lk.qoq_daily_avg_pct}%` : "首周无环比";
    const isRouteMat = d.matrix_mode === "dimension" || d.matrix_mode === "order_route";
    const dimHeatTitle = isRouteMat ? "区域 / 线路 × 自然周净销售热力图" : "头部门店 × 自然周热力图";
    const dimHeatMeta = d.matrix_mode === "order_route" ? "来自销售单区域" : "";

    return `
      ${sec("01", `最近自然周表现 · ${lk.week_label || "—"}`, "残周按实际天数折算日均")}
      <div class="grid g4">
        ${moneyKpiBox("最新周净销售", lk.net_sales_cents, `${lk.week_label || "—"}（${lk.days_in_week || 0} 天）`, "", "b", { badgeText: `${lk.days_in_week || 0} 天`, badgeCls: "p-b" })}
        ${moneyKpiBox("最新周日均净销", lk.daily_avg_net_sales_cents, qoqTxt, lk.qoq_daily_avg_pct == null ? "" : (lk.qoq_daily_avg_pct < 0 ? "neg" : "pos"), lk.qoq_daily_avg_pct == null ? "b" : (lk.qoq_daily_avg_pct < 0 ? "r" : "g"), { badgeText: lk.qoq_daily_avg_pct != null ? `${lk.qoq_daily_avg_pct > 0 ? "▲ +" : "▼ "}${lk.qoq_daily_avg_pct}%` : "首周", badgeCls: lk.qoq_daily_avg_pct == null ? "p-n" : lk.qoq_daily_avg_pct < 0 ? "p-r" : "p-g" })}
        ${moneyKpiBox("期间净销售总计", d.period_net_sales_cents, d.period_net_sales_cents != null ? `共 ${weeks.length} 周汇总 · 悬停看精确原值` : "未接完整售后表", "", "g", { badgeText: `${weeks.length} 周`, badgeCls: "p-g" })}
        ${kpiBox("最新周有单门店", `${lk.store_count || 0}`, `有效订单 ${lk.order_count || 0} 单`, "", "b", { rawValHtml: `${esc(lk.store_count || 0)}<span class="unit">家</span>`, badgeText: `${lk.order_count || 0} 单`, badgeCls: "p-p" })}
      </div>
      ${sec("02", "周度趋势与明细对照")}
      ${card("周节奏双轴图（日均净销 vs 有单门店数）", '<div id="wk-chart" class="ch"></div>', "残周按实际天数折算日均")}
      <div style="margin-top:14px">${card("自然周经营明细表", wTable, `共 ${weeks.length} 周${missingCostHint}`)}</div>
      ${sec("03", "区域 / 门店与热销商品周度热力")}
      <div class="grid g2">
        ${card(dimHeatTitle, '<div id="wk-dim-heat" class="ch l"></div>', dimHeatMeta, dimStreak || "暂无连续下滑预警")}
        ${card("热销商品 × 自然周动销热力图", '<div id="wk-sku-heat" class="ch l"></div>', "TOP 10 热销品")}
      </div>
    `;
  }

  function mountWeeklyCharts(env) {
    if (env.availability.status === "locked") return;
    const weeks = env.data.weeks || [];
    const wLabels = weeks.map((w) => w.week_label);
    C.barLine($("wk-chart"), {
      rows: weeks.map((w) => ({ label: w.week_label, barValue: w.daily_avg_net_sales_cents, lineValue: w.store_count })),
      barName: "日均净销售",
      lineName: "有单门店数",
      lineColor: "#e8780c",
    });
    C.heatmap($("wk-dim-heat"), {
      cols: wLabels,
      rows: filterZeroHeatmapRows(env.data.dimension_week_matrix || []),
      showTotal: true,
      showColTotals: true,
    });
    C.heatmap($("wk-sku-heat"), {
      cols: wLabels,
      rows: filterZeroHeatmapRows(env.data.sku_week_matrix || []).slice(0, 10),
      showTotal: true,
    });
  }

  const OPS_QUAD_OPTIONS = [
    ["all", "全部"],
    ["核心高频店", "核心高频店"],
    ["高潜培育店", "高潜培育店"],
    ["低频大单店", "低频大单店"],
    ["待激活店", "待激活店"],
  ];

  function opsQuadPillCls(quad) {
    if (quad === "核心高频店") return "p-g";
    if (quad === "高潜培育店") return "p-b";
    if (quad === "低频大单店") return "p-o";
    if (quad === "待核") return "p-y";
    return "p-n";
  }

  function filterOpsStores(items, regionFilter, quadFilter, searchRaw) {
    const q = String(searchRaw || "").trim().toLowerCase();
    return (Array.isArray(items) ? items : []).filter((r) => {
      if (regionFilter && regionFilter !== "all") {
        const rNames = Array.isArray(r.region_names) && r.region_names.length
          ? r.region_names.map(String)
          : [String(r.region_name || "")];
        if (!rNames.includes(regionFilter)) return false;
      }
      if (quadFilter && quadFilter !== "all" && String(r.quadrant || "") !== quadFilter) {
        return false;
      }
      if (q) {
        const hay = `${r.store_name || ""} ${r.region_name || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function buildOpsStoreRowsHtml(items, showFin, regionFilter, quadFilter, searchRaw, showAll) {
    const filtered = filterOpsStores(items, regionFilter, quadFilter, searchRaw);
    const colSpan = showFin ? 12 : 9;
    if (!filtered.length) {
      return {
        html: `<tr><td colspan="${colSpan}" class="l">当前筛选下暂无匹配门店</td></tr>`,
        filteredCount: 0,
        shownCount: 0,
      };
    }
    const visible = showAll ? filtered : filtered.slice(0, 50);
    const html = visible
      .map((r) => {
        const netCell = r.net_sales_cents != null ? esc(C.fmtYuan(r.net_sales_cents)) : "待核";
        const aovCell = r.avg_order_value_cents != null ? esc(C.fmtYuan(r.avg_order_value_cents)) : "待核";
        const retRateCell = r.return_rate_pct != null ? esc(fmtPct(r.return_rate_pct)) : "待核";
        const finCells = showFin
          ? `<td>${r.gross_profit_one_cents != null ? `${esc(C.fmtYuan(r.gross_profit_one_cents))}${Number(r.missing_cost_rows || 0) > 0 ? '<span class="num-sub"> 部分待核</span>' : ""}` : "待核"}</td><td style="color:${marginColor(r.gross_margin_one_pct)}">${r.gross_margin_one_pct != null ? esc(fmtPct(r.gross_margin_one_pct)) : "待核"}</td><td>${r.has_overdue_ar === true ? '<span class="pill p-r">有逾期欠款</span>' : r.has_overdue_ar === false ? '<span class="pill p-g">正常</span>' : "—"}</td>`
          : "";
        return `<tr>${clipCell(r.store_name, "cell-clip-sm")}${clipCell(r.region_name || "—", "cell-clip-sm")}<td><span class="pill ${opsQuadPillCls(r.quadrant)}">${esc(r.quadrant || "待核")}</span></td><td>${netCell}</td><td>${esc(r.order_count || 0)}</td><td>${aovCell}</td><td>${esc(r.active_skus || 0)}</td><td>${retRateCell}</td>${finCells}<td>${docLinkHtml(r.last_doc_no, r.detail_url, "sales_order")}</td></tr>`;
      })
      .join("");
    return { html, filteredCount: filtered.length, shownCount: visible.length };
  }

  function renderOperations(env) {
    if (env.availability.status === "locked") return missBox("门店与区域", env.availability);
    const d = env.data || {};
    const k = d.kpi || {};
    const showFin = canSeeFinanceUi();
    const canDistill = ((state.boot && state.boot.tabs) || []).some((t) => t.id === "distill-insights");
    const opRetBanner = k.return_coverage_status && k.return_coverage_status !== "complete"
      ? `<div class="verdict org"><div class="verdict-body"><div class="lb">口径披露</div><div class="tx">${esc(k.return_coverage_note || "部分日期缺售后资料，缺售后日的日净销售、销退率与门店产出标待核")}</div></div></div>`
      : "";

    const kpiCardsHtml = showFin
      ? [
          moneyKpiBox(
            "终端期间净销售",
            k.terminal_net_sales_cents,
            `退前毛销 ${k.terminal_gross_sales_cents != null ? fmtMoneyText(k.terminal_gross_sales_cents) : "待核"} · 销退率 ${k.terminal_return_rate_pct != null ? fmtPct1(k.terminal_return_rate_pct) : "待核"}`,
            "",
            "b",
            { badgeText: "终端口径", badgeCls: "p-b" },
          ),
          moneyKpiBox(
            "终端已核毛利一",
            k.terminal_gp1_cents,
            `毛利率 ${k.terminal_gm1_pct != null ? fmtPct1(k.terminal_gm1_pct) : "待核"}${Number(k.terminal_missing_cost_rows || 0) > 0 ? ` · ${k.terminal_missing_cost_rows} 行成本待核` : ""}`,
            k.terminal_gp1_cents != null && k.terminal_gp1_cents < 0 ? "neg" : "",
            k.terminal_gp1_cents != null && k.terminal_gp1_cents < 0 ? "r" : "g",
            { badgeText: `毛利率 ${k.terminal_gm1_pct != null ? fmtPct1(k.terminal_gm1_pct) : "待核"}`, badgeCls: "p-g" },
          ),
          moneyKpiBox(
            "店均净销产出",
            k.avg_store_output_cents,
            `客单价 ${k.avg_order_value_cents != null ? fmtMoneyText(k.avg_order_value_cents) : "待核"} · ${k.terminal_order_count || 0} 笔订单`,
            "",
            "b",
            { badgeText: `${k.ordered_terminal_count || 0} 店有单`, badgeCls: "p-b" },
          ),
          kpiBox(
            "终端开单率",
            fmtPct(k.terminal_order_rate_pct),
            `有单 ${k.ordered_terminal_count || 0} / 建档 ${k.total_terminals || 0} 家`,
            "",
            "g",
            { badgeText: `${k.ordered_terminal_count || 0} 家有单`, badgeCls: "p-g" },
          ),
          k.overdue_ar_terminal_count != null
            ? kpiBox(
                "逾期欠款门店",
                `${k.overdue_ar_terminal_count} 家`,
                `新开 ${k.new_terminals || 0} · 活跃 ${k.active_terminals || 0} 家`,
                k.overdue_ar_terminal_count > 0 ? "warn" : "",
                k.overdue_ar_terminal_count > 0 ? "r" : "g",
                {
                  badgeText: k.overdue_ar_terminal_count > 0 ? "需关注" : "正常",
                  badgeCls: k.overdue_ar_terminal_count > 0 ? "p-r" : "p-g",
                },
              )
            : kpiBox(
                "新开 / 活跃客户",
                `${k.new_terminals || 0} / ${k.active_terminals || 0}`,
                `单品依赖店 ${fmtPct1(k.single_sku_store_ratio_pct)}`,
                "",
                "y",
                { badgeText: "活跃底盘", badgeCls: "p-y" },
              ),
        ].join("")
      : [
          moneyKpiBox(
            "终端期间净销售",
            k.terminal_net_sales_cents,
            `退前毛销 ${k.terminal_gross_sales_cents != null ? fmtMoneyText(k.terminal_gross_sales_cents) : "待核"} · 销退率 ${k.terminal_return_rate_pct != null ? fmtPct1(k.terminal_return_rate_pct) : "待核"}`,
            "",
            "b",
            { badgeText: "终端口径", badgeCls: "p-b" },
          ),
          moneyKpiBox(
            "店均净销产出",
            k.avg_store_output_cents,
            `有单终端 ${k.ordered_terminal_count || 0} 家`,
            "",
            "b",
            { badgeText: "产出效率", badgeCls: "p-b" },
          ),
          moneyKpiBox(
            "单均订单金额",
            k.avg_order_value_cents,
            `共 ${k.terminal_order_count || 0} 笔有效订单`,
            "",
            "b",
            { badgeText: `${k.terminal_order_count || 0} 笔`, badgeCls: "p-b" },
          ),
          kpiBox(
            "终端开单率",
            fmtPct(k.terminal_order_rate_pct),
            `有单 ${k.ordered_terminal_count || 0} / 建档 ${k.total_terminals || 0} 家`,
            "",
            "g",
            { badgeText: `${k.ordered_terminal_count || 0} 家有单`, badgeCls: "p-g" },
          ),
          kpiBox(
            "新开 / 活跃客户",
            `${k.new_terminals || 0} / ${k.active_terminals || 0}`,
            `单品依赖店占比 ${fmtPct1(k.single_sku_store_ratio_pct)}`,
            "",
            "y",
            { badgeText: "活跃底盘", badgeCls: "p-y" },
          ),
        ].join("");

    const triageBarAction = canDistill
      ? `<button type="button" class="btn-primary btn-sm" data-goto="distill-insights">前往「商圈与卖进」排噪与扩品 →</button>`
      : `<a class="btn-primary btn-sm" href="${esc(API.withDemo("/cockpit/m"))}">打开手机版「顺路三卡」看进店话术 →</a>`;
    const triageGuideBar = `
      <div class="wb-inline-bar" style="margin:12px 0 6px">
        <span>本页聚焦已发生的「区域与单店绩效产出账」。老店停购排噪（剔除节假日/大雨假异常）与同商圈未铺好品挖潜已统一收口至作战台。</span>
        ${triageBarAction}
      </div>
    `;

    // Section 02: 区域 / 线路绩效产出对比
    const rp = d.region_performance || {};
    const regRows = Array.isArray(rp.rows) ? rp.rows : [];
    const activeRegFilter = regRows.some((r) => r.region_name === state.opsRegionFilter)
      ? state.opsRegionFilter
      : "all";
    let regionCardHtml = "";
    if (regRows.length > 0) {
      const overlapSuffix = rp.has_multi_bind_overlap
        ? " · 含共管重叠（总额以顶部去重净销为准）"
        : "";
      const regMeta = (rp.mode === "dimension"
        ? "按区域维度档案 · 点击行联动筛选下方门店"
        : "按销售单线路 · 点击行联动筛选下方门店") + overlapSuffix;
      const regTbody = regRows
        .map((r) => {
          const isOn = activeRegFilter === r.region_name;
          const storeCntCell = r.total_terminals != null
            ? `${esc(r.ordered_terminals)}/${esc(r.total_terminals)} (${r.order_rate_pct != null ? esc(fmtPct1(r.order_rate_pct)) : "—"})`
            : `${esc(r.ordered_terminals)} 家`;
          const shareCell = r.share_pct != null
            ? esc(fmtPct(r.share_pct))
            : (rp.has_multi_bind_overlap && r.net_sales_cents != null ? "共管不计占比" : "待核");
          const regFinCells = showFin
            ? `<td>${r.gross_profit_one_cents != null ? `${esc(C.fmtYuan(r.gross_profit_one_cents))}${Number(r.missing_cost_rows || 0) > 0 ? '<span class="num-sub"> 部分待核</span>' : ""}` : "待核"}</td><td style="color:${marginColor(r.gross_margin_one_pct)}">${r.gross_margin_one_pct != null ? esc(fmtPct(r.gross_margin_one_pct)) : "待核"}</td>`
            : "";
          return `<tr class="${isOn ? "is-selected" : ""}" style="cursor:pointer${isOn ? ";background:var(--brand-bg, rgba(47,111,222,0.08))" : ""}" data-ops-region="${esc(r.region_name)}">${clipCell(r.region_name, "cell-clip-sm")}<td>${storeCntCell}</td><td>${r.net_sales_cents != null ? esc(C.fmtYuan(r.net_sales_cents)) : "待核"}</td><td>${shareCell}</td><td>${r.avg_store_output_cents != null ? esc(C.fmtYuan(r.avg_store_output_cents)) : "待核"}</td><td>${esc(r.order_count || 0)}</td><td>${esc(r.active_skus || 0)}</td><td>${r.return_rate_pct != null ? esc(fmtPct(r.return_rate_pct)) : "待核"}</td>${regFinCells}</tr>`;
        })
        .join("");
      regionCardHtml = card(
        "区域 / 线路绩效产出对比表",
        `<div class="tw"><table class="sticky-col"><thead><tr><th class="l">区域 / 线路</th><th>有单门店</th><th>期间净销售</th><th>销售占比</th><th>店均产出</th><th>订单数</th><th>动销品数</th><th>销退率</th>${showFin ? "<th>已核毛利一</th><th>毛利率</th>" : ""}</tr></thead><tbody id="op-region-tbody">${regTbody}</tbody></table></div>`,
        regMeta,
      );
    } else {
      const regEmptyText = showFin
        ? "补充客户区域档案或含线路的销售单后，自动点亮分区域营收与毛利绩效对比。"
        : "补充客户区域档案或含线路的销售单后，自动点亮分区域营收绩效对比。";
      regionCardHtml = card(
        "区域 / 线路绩效产出对比表",
        `<p style="color:var(--sub);line-height:1.8;margin:4px 0">${esc(regEmptyText)}</p>`,
        "待补充区域归属",
      );
    }

    // Section 03: 四象限与每日节奏 + 精简生命周期摘要
    const sq = d.store_quadrant || {};
    const medPop = sq.median_population_count || sq.total_ordered_stores || (sq.items || []).length;
    const dispCnt = sq.display_count || (sq.items || []).length;
    const omitCnt = Number(sq.omitted_count || 0);
    const quadMeta = omitCnt > 0
      ? `前 ${dispCnt} 家 · 中位线按全部 ${medPop} 家计算`
      : `中位线按全部 ${medPop} 家有单客户计算`;
    const quadFoot = omitCnt > 0
      ? `散点展示净销前 <b>${dispCnt}</b> 家（合计 ${C.fmtWan(sq.display_net_cents)}）；其余 <b>${omitCnt}</b> 家合计 ${C.fmtWan(sq.omitted_net_cents)} 未逐点绘制；中位线按全部 <b>${medPop}</b> 家有单客户计算。`
      : `气泡大小代表该店动销商品数；中位线按全部 <b>${medPop}</b> 家有单客户计算，可切换「聚焦主体 / 排名分位」查看分布。`;
    const lc = d.lifecycle_summary || {};
    const lcSummaryHtml = `<div class="ar-chips" style="margin:8px 0 0"><span class="pill p-b">新开 ${esc(lc.new || 0)}</span><span class="pill p-g">活跃 ${esc(lc.active || 0)}</span><span class="pill p-o">沉默 ${esc(lc.silent || 0)}</span><span class="pill p-r">流失 ${esc(lc.churn_risk || 0)}</span><span class="pill p-n">未下单 ${esc(lc.never_ordered || 0)}</span></div>`;

    // Section 04: 门店绩效产出排行明细表
    const sp = d.store_performance || {};
    const spItems = Array.isArray(sp.items) ? sp.items : [];
    const quadCounts = { all: spItems.length };
    spItems.forEach((item) => {
      const qk = String(item.quadrant || "");
      quadCounts[qk] = (quadCounts[qk] || 0) + 1;
    });
    const quadChipsHtml = OPS_QUAD_OPTIONS
      .filter(([key]) => key === "all" || (quadCounts[key] || 0) > 0)
      .map(
        ([key, lbl]) =>
          `<button type="button" class="ar-chip${state.opsQuadFilter === key ? " on" : ""}" data-ops-qf="${esc(key)}">${esc(lbl)} <span class="ar-cnt">${quadCounts[key] || 0}</span></button>`,
      )
      .join("");
    const regFilterBadge = activeRegFilter !== "all"
      ? `<span class="pill p-b" id="op-region-active-pill">区域：${esc(activeRegFilter)}</span><button type="button" class="btn-ghost btn-sm" id="op-region-clear">清除区域筛选</button>`
      : "";
    const storeRes = buildOpsStoreRowsHtml(
      spItems,
      showFin,
      activeRegFilter,
      state.opsQuadFilter,
      state.opsStoreSearch,
      state.opsShowAllStores,
    );
    const storeToolsHtml = `
      <div class="tbl-bar" style="flex-wrap:wrap;gap:8px;margin-bottom:8px">
        <div class="ar-chips" style="margin:0">${quadChipsHtml}</div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <span id="op-region-badge" style="display:inline-flex;align-items:center;gap:6px">${regFilterBadge}</span>
          <input type="search" id="op-store-search" value="${esc(state.opsStoreSearch)}" placeholder="搜索门店名或区域…" aria-label="搜索门店名或区域" />
        </div>
      </div>
    `;
    const spMeta = sp.truncated
      ? `展示净销前 ${spItems.length} 家（全量有单 ${sp.total_count} 家）`
      : `共 ${sp.total_count || spItems.length} 家有单终端`;
    const storeFootHtml = `
      <div class="wb-inline-bar" style="margin-top:0" id="op-store-foot">
        <span id="op-store-count-text">当前显示 ${storeRes.shownCount} / ${storeRes.filteredCount} 家匹配门店</span>
        ${storeRes.filteredCount > 50 ? `<button type="button" class="btn-ghost btn-sm" id="op-store-expand">${state.opsShowAllStores ? "收起至前 50 家" : `展开全部 ${storeRes.filteredCount} 家门店`}</button>` : ""}
      </div>
    `;

    return `
      ${opRetBanner}
      ${sec("01", "门店与区域绩效产出总览", "终端口径确定性核算，严守缺售后/缺成本三态待核")}
      <div class="grid g5">
        ${kpiCardsHtml}
      </div>
      ${triageGuideBar}
      ${sec("02", "区域 / 线路绩效产出对比")}
      <div>${regionCardHtml}</div>
      ${sec("03", "门店价值四象限与客户节奏")}
      <div class="grid g2">
        ${card("门店价值四象限（净销售 × 下单频次）", '<div id="op-quad" class="ch l"></div>', quadMeta, quadFoot)}
        ${card("每日下单节奏（净销 vs 门店数）", `<div id="op-daily" class="ch s"></div>${lcSummaryHtml}`, "柱=日净销售 · 线=下单门店数")}
      </div>
      ${sec("04", "门店绩效产出排行明细与近期日销热力")}
      <div>${card("门店绩效产出排行明细表", `${storeToolsHtml}<div class="tw"><table class="sticky-col"><thead><tr><th class="l">门店名称</th><th class="l">区域 / 线路</th><th>价值分层</th><th>期间净销售</th><th>订单数</th><th>客单价</th><th>动销品数</th><th>销退率</th>${showFin ? "<th>已核毛利一</th><th>毛利率</th><th>应收风险</th>" : ""}<th>最近原单</th></tr></thead><tbody id="op-store-tbody">${storeRes.html}</tbody></table></div>`, spMeta, storeFootHtml)}</div>
      <div style="margin-top:14px">${card("近14日区域 / 头部门店日销热力图", '<div id="op-heat" class="ch"></div>', (d.daily_heatmap && d.daily_heatmap.mode === "dimension") ? "按归属线路" : "按头部门店")}</div>
    `;
  }

  function mountOperationsCharts(env) {
    if (env.availability.status === "locked") return;
    const d = env.data || {};
    const showFin = canSeeFinanceUi();
    C.barLine($("op-daily"), {
      rows: (d.daily_series || []).filter((r) => r.net_sales_cents != null).map((r) => ({ label: r.date.slice(5), barValue: r.net_sales_cents, lineValue: r.store_count })),
      barName: "日净销售",
      lineName: "下单门店数",
      lineColor: "#e8780c",
      height: 280,
    });
    const q = d.store_quadrant || {};
    C.scatterQuadrant($("op-quad"), {
      rows: (q.items || []).filter((x) => x.net_sales_cents != null).map((x) => ({
        label: x.store_name,
        fullLabel: x.store_name,
        x: x.net_sales_cents,
        y: x.order_count,
        size: x.active_skus,
        quadrant: x.quadrant,
      })),
      xMedian: q.x_median,
      yMedian: q.y_median,
      xLabel: "期间净销售额",
      yLabel: "有效下单次数",
      quadLabels: ["核心高频店", "高潜培育店", "低频大单店", "待激活店"],
      formatX: C.fmtYuan,
      height: 340,
    });
    const dh = d.daily_heatmap || {};
    C.heatmap($("op-heat"), { cols: dh.cols || [], rows: dh.rows || [], showTotal: true, emptyText: "暂无近14日门店热力数据" });

    document.querySelectorAll("[data-goto]").forEach((el) => {
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        goTab(el.dataset.goto);
      });
    });

    const spItems = (d.store_performance && Array.isArray(d.store_performance.items))
      ? d.store_performance.items
      : [];
    const regRows = (d.region_performance && Array.isArray(d.region_performance.rows))
      ? d.region_performance.rows
      : [];

    const refreshStoreTable = () => {
      const effRegion = regRows.some((r) => r.region_name === state.opsRegionFilter)
        ? state.opsRegionFilter
        : "all";
      const res = buildOpsStoreRowsHtml(
        spItems,
        showFin,
        effRegion,
        state.opsQuadFilter,
        state.opsStoreSearch,
        state.opsShowAllStores,
      );
      const tbody = $("op-store-tbody");
      if (tbody) tbody.innerHTML = res.html;
      const countEl = $("op-store-count-text");
      if (countEl) {
        countEl.textContent = `当前显示 ${res.shownCount} / ${res.filteredCount} 家匹配门店`;
      }
      const badgeEl = $("op-region-badge");
      if (badgeEl) {
        badgeEl.innerHTML = effRegion !== "all"
          ? `<span class="pill p-b" id="op-region-active-pill">区域：${esc(effRegion)}</span><button type="button" class="btn-ghost btn-sm" id="op-region-clear">清除区域筛选</button>`
          : "";
        const clearBtn = $("op-region-clear");
        if (clearBtn) {
          clearBtn.addEventListener("click", () => {
            state.opsRegionFilter = "all";
            state.opsShowAllStores = false;
            syncRegionHighlights();
            refreshStoreTable();
          });
        }
      }
      const footEl = $("op-store-foot");
      if (footEl) {
        const oldExpand = $("op-store-expand");
        if (res.filteredCount > 50) {
          if (oldExpand) {
            oldExpand.textContent = state.opsShowAllStores
              ? "收起至前 50 家"
              : `展开全部 ${res.filteredCount} 家门店`;
          } else {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "btn-ghost btn-sm";
            btn.id = "op-store-expand";
            btn.textContent = state.opsShowAllStores
              ? "收起至前 50 家"
              : `展开全部 ${res.filteredCount} 家门店`;
            btn.addEventListener("click", () => {
              state.opsShowAllStores = !state.opsShowAllStores;
              refreshStoreTable();
            });
            footEl.appendChild(btn);
          }
        } else if (oldExpand && oldExpand.parentNode) {
          oldExpand.parentNode.removeChild(oldExpand);
        }
      }
    };

    const syncRegionHighlights = () => {
      document.querySelectorAll("tr[data-ops-region]").forEach((tr) => {
        const isOn = tr.dataset.opsRegion === state.opsRegionFilter;
        if (tr.classList) tr.classList.toggle("is-selected", isOn);
        if (tr.style) tr.style.background = isOn ? "var(--brand-bg, rgba(47,111,222,0.08))" : "";
      });
    };

    document.querySelectorAll("tr[data-ops-region]").forEach((tr) => {
      tr.addEventListener("click", () => {
        const name = tr.dataset.opsRegion || "all";
        state.opsRegionFilter = state.opsRegionFilter === name ? "all" : name;
        state.opsShowAllStores = false;
        syncRegionHighlights();
        refreshStoreTable();
      });
    });

    document.querySelectorAll("button[data-ops-qf]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.opsQuadFilter = btn.dataset.opsQf || "all";
        state.opsShowAllStores = false;
        document.querySelectorAll("button[data-ops-qf]").forEach((b) => {
          if (b.classList) b.classList.toggle("on", b === btn);
        });
        refreshStoreTable();
      });
    });

    const searchInput = $("op-store-search");
    if (searchInput) {
      searchInput.addEventListener("input", () => {
        state.opsStoreSearch = searchInput.value || "";
        state.opsShowAllStores = false;
        refreshStoreTable();
      });
    }

    const clearInit = $("op-region-clear");
    if (clearInit) {
      clearInit.addEventListener("click", () => {
        state.opsRegionFilter = "all";
        state.opsShowAllStores = false;
        syncRegionHighlights();
        refreshStoreTable();
      });
    }

    const expandInit = $("op-store-expand");
    if (expandInit) {
      expandInit.addEventListener("click", () => {
        state.opsShowAllStores = !state.opsShowAllStores;
        refreshStoreTable();
      });
    }
  }

  function buildProductSkuRowsHtml(items, hasGp, showZero, abcFilter, catFilter) {
    const hasPos = items.some((x) => x.net_sales_cents != null && Number(x.net_sales_cents) > 0);
    let filtered = (!showZero && hasPos)
      ? items.filter((x) => x.net_sales_cents == null || Number(x.net_sales_cents) !== 0)
      : items;
    if (abcFilter && abcFilter !== "all") {
      filtered = filtered.filter((x) => String(x.abc_class || "") === abcFilter);
    }
    if (catFilter && catFilter !== "all") {
      filtered = filtered.filter((x) => String(x.base_category || "") === catFilter);
    }
    const colSpan = hasGp ? 11 : 9;
    if (!filtered.length) {
      return `<tr><td colspan="${colSpan}" class="l">当前筛选下暂无匹配商品</td></tr>`;
    }
    return filtered.map((x) => `<tr>${skuCellHtml(x.sku, x.product_name)}${clipCell(x.base_category, "cell-clip-sm")}<td><span class="pill ${x.abc_class === "A" ? "p-g" : x.abc_class === "B" ? "p-b" : x.abc_class === "待核" ? "p-o" : "p-n"}">${esc(x.abc_class)}</span></td><td>${x.net_sales_cents != null ? C.fmtYuan(x.net_sales_cents) : "—"}</td><td>${x.share_pct != null ? fmtPct(x.share_pct) : "—"}</td><td>${x.ordered_terminals}</td><td>${fmtPct(x.distribution_pct)}</td><td>${x.recent_7d_daily_cents != null && x.period_daily_cents != null ? `${C.fmtYuan(x.recent_7d_daily_cents)}<span class="num-sub"> / ${C.fmtYuan(x.period_daily_cents)}</span>` : "—"}</td>${hasGp ? `<td>${x.gross_profit_one_cents != null ? C.fmtYuan(x.gross_profit_one_cents) : "—"}</td><td>${x.gross_margin_one_pct != null ? fmtPct(x.gross_margin_one_pct) : "—"}</td>` : ""}<td><button type="button" class="btn-ghost btn-sm btn-sku-attr" data-sku="${esc(x.sku)}" data-name="${esc(x.product_name || x.sku)}">波动归因</button></td></tr>`).join("");
  }

  function renderProducts(env) {
    if (env.availability.status === "locked") return missBox("商品动销", env.availability);
    const d = env.data;
    const k = d.kpi || {};
    const items = d.sku_items || [];
    const canSeeCost = canSeeDemoFinance();
    const hasGp = canSeeCost && items.some((x) => x.gross_profit_one_cents != null);
    const skuMissingCostHint = canSeeCost && !hasGp && items.some((x) => x.gross_profit_one_cents !== undefined) ? "未接进价（暂不显示毛利）" : "";
    const zeroCount = items.filter((x) => x.net_sales_cents != null && Number(x.net_sales_cents) === 0).length;
    const hasPos = items.some((x) => x.net_sales_cents != null && Number(x.net_sales_cents) > 0);
    const skuRows = buildProductSkuRowsHtml(items, hasGp, state.showZeroSkus, state.prodAbcFilter, state.prodCatFilter);
    const rawOppList = d.opportunity_stores || [];
    const skuGapList = d.sku_gap_opportunity_stores || [];
    const unopenedRows = rawOppList
      .map(
        (o) =>
          `<tr><td class="cell-clip"><span class="sku-main">${esc(o.customer_name)}</span>${o.last_order_date ? `<span class="opp-sub">末单 ${esc(o.last_order_date)}</span>` : ""}</td>${clipCell(o.dim_node_name || "未分配", "cell-clip-sm")}<td>${o.hist_sales_cents ? esc(fmtMoneyText(o.hist_sales_cents)) : "—"}</td><td><span class="pill p-r">未开单</span></td></tr>`,
      )
      .join("");
    const gapRows = skuGapList
      .map(
        (g) =>
          `<tr><td class="cell-clip"><span class="sku-main">${esc(g.customer_name)}</span><span class="opp-sub" title="${esc((g.missing_a_names || []).join("、"))}">缺：${esc((g.missing_a_names || []).join("、"))}</span></td>${clipCell(g.dim_node_name || "未分配", "cell-clip-sm")}<td>${g.period_sales_cents ? esc(fmtMoneyText(g.period_sales_cents)) : "—"}</td><td><span class="pill p-b">缺 ${g.missing_a_count} 个A品</span></td></tr>`,
      )
      .join("");
    const oppRows = unopenedRows + gapRows;
    const oppMeta = `未开单 ${rawOppList.length} 家` + (skuGapList.length ? ` · 缺主力A品 ${skuGapList.length} 家` : "");
    const retBanner = k.return_coverage_status && k.return_coverage_status !== "complete"
      ? `<div class="verdict org"><div class="verdict-body"><div class="lb">口径披露</div><div class="tx">${esc(k.return_coverage_note || "售后资料未覆盖全期，商品净销、占比与 ABC 分级标待核")}</div></div></div>`
      : "";
    const pq = d.product_quadrant || {};
    const pqPop = pq.median_population_count || (pq.items || []).length;
    const pqDisp = pq.display_count || (pq.items || []).length;
    const pqOmit = Number(pq.omitted_count || 0);
    const pqFoot = pqOmit > 0
      ? `横轴为连续「期间净销售额」，纵轴为「终端铺货率(%)」。散点展示头部 <b>${pqDisp}</b> 个核心贡献品（合计 ${C.fmtWan(pq.display_net_cents)}）；其余 <b>${pqOmit}</b> 个长尾品（合计 ${C.fmtWan(pq.omitted_net_cents)}）未逐点堆叠；中位线仍按全部 <b>${pqPop}</b> 个动销品计算。`
      : `横轴为连续「期间净销售额」，纵轴为「终端铺货率(%)」，气泡大小代表有单门店数；中位线按全部 <b>${pqPop}</b> 个动销品计算，支持切换「聚焦主体 / 排名分位」。`;
    const catSummary = Array.isArray(d.category_summary) ? d.category_summary : [];
    const catHasGp = canSeeCost && catSummary.some((c) => c.gross_profit_one_cents != null);
    const catRows = catSummary
      .map(
        (c) =>
          `<tr>${clipCell(c.category, "cell-clip")}<td>${c.sku_count} 品</td><td>${c.net_sales_cents != null ? C.fmtYuan(c.net_sales_cents) : "—"}</td><td>${c.share_pct != null ? fmtPct(c.share_pct) : "—"}</td><td>${c.ordered_terminals} 家</td><td>${fmtPct(c.distribution_pct)}</td>${catHasGp ? `<td>${c.gross_profit_one_cents != null ? C.fmtYuan(c.gross_profit_one_cents) : "—"}</td><td>${c.gross_margin_one_pct != null ? fmtPct(c.gross_margin_one_pct) : "—"}</td>` : ""}</tr>`,
      )
      .join("");
    const catCardHtml = catSummary.length
      ? `<div style="margin-top:14px">${card("品类贡献与终端铺货总览（先看品类再钻单品）", `<div class="tw"><table class="sticky-col"><thead><tr><th class="l">商品品类</th><th>动销品数</th><th>净销售额</th><th>销售占比</th><th>有单终端</th><th>品类铺货率</th>${catHasGp ? "<th>毛利一</th><th>毛利率</th>" : ""}</tr></thead><tbody>${catRows}</tbody></table></div>`, `前 ${catSummary.length} 大主力品类`)}</div>`
      : "";
    const useTrendHeat =
      d.heatmap_mode !== "dimension" &&
      d.sku_trend_heatmap &&
      Array.isArray(d.sku_trend_heatmap.rows) &&
      d.sku_trend_heatmap.rows.length > 0;
    const prHeatTitle =
      d.heatmap_mode === "dimension"
        ? "区域 / 线路 × 热销商品动销热力图"
        : useTrendHeat
          ? "热销商品 × 近期日动销热力图"
          : "品类 × 热销商品动销热力图";
    const prHeatMeta = useTrendHeat ? "TOP 12 热销品 · 近期交易日" : "TOP 6 热销品 · 按商品中文名称展示";
    const toggleHtml = zeroCount > 0 && hasPos
      ? `<div class="tbl-bar"><span>当前展示有动销商品（共 <b>${items.length - (state.showZeroSkus ? 0 : zeroCount)}</b> / ${items.length} 品）</span><button type="button" id="btn-toggle-zero-sku" class="tbl-toggle${state.showZeroSkus ? " on" : ""}">${state.showZeroSkus ? `仅看有动销品（隐藏 ${zeroCount} 个 0 动销品）` : `显示 0 动销 / 滞销品（已隐藏 ${zeroCount} 品）`}</button></div>`
      : "";

    // 卡片即筛选：ABC 等级 + 主力品类一键联动筛选商品明细表
    const abcCafHtml = `
      <div class="caf-strip" id="pr-caf-strip">
        <button type="button" class="caf-card${state.prodAbcFilter === "all" && state.prodCatFilter === "all" ? " on" : ""}" data-pr-abc="all"><span class="caf-k">全部动销商品</span><span class="caf-v">${k.active_sku_count || items.length} 品</span><span class="caf-s">点击重置筛选</span></button>
        <button type="button" class="caf-card c-grn${state.prodAbcFilter === "A" ? " on" : ""}" data-pr-abc="A"><span class="caf-k">主力 A 类品</span><span class="caf-v">${k.a_count || 0} 品</span><span class="caf-s">头部 80% 核心营收</span></button>
        <button type="button" class="caf-card${state.prodAbcFilter === "B" ? " on" : ""}" data-pr-abc="B"><span class="caf-k">腰部 B 类品</span><span class="caf-v">${k.b_count || 0} 品</span><span class="caf-s">稳健补充贡献</span></button>
        <button type="button" class="caf-card c-mut${state.prodAbcFilter === "C" ? " on" : ""}" data-pr-abc="C"><span class="caf-k">长尾 C 类品</span><span class="caf-v">${k.c_count || 0} 品</span><span class="caf-s">排查滞销与淘汰</span></button>
        ${catSummary.slice(0, 6).map((c) => `<button type="button" class="caf-card${state.prodCatFilter === c.category ? " on" : ""}" data-pr-cat="${esc(c.category)}"><span class="caf-k">${esc(c.category)}</span><span class="caf-v">${esc(fmtMoneyText(c.net_sales_cents))}</span><span class="caf-s">${c.sku_count} 品 · 铺货 ${fmtPct1(c.distribution_pct)}</span></button>`).join("")}
      </div>
    `;

    const canDistillProd = ((state.boot && state.boot.tabs) || []).some((t) => t.id === "distill-insights");
    const oppFootHtml = canDistillProd
      ? `<div class="wb-inline-bar" style="margin-top:0"><span>此处按全盘 A 类大品粗筛；如需剔除亏损品、逾期户与节雨噪的同业态精准推荐：</span><button type="button" class="btn-ghost btn-sm" data-goto="distill-insights">去「商圈与卖进」精准扩品 →</button></div>`
      : "";
    return `
      ${retBanner}
      ${sec("01", "商品动销与 ABC 结构", "点击下方 ABC 或品类小卡直接筛选单品明细")}
      <div class="grid g4">
        ${kpiBox("动销商品数", `${k.active_sku_count}`, k.pending_abc_count ? `分级待核 ${k.pending_abc_count} 品` : `主力A ${k.a_count} · 腰部B ${k.b_count} · 长尾C ${k.c_count}`, "", "b", { rawValHtml: `${esc(k.active_sku_count)}<span class="unit">品</span>`, badgeText: `A类 ${k.a_count} 品`, badgeCls: "p-g" })}
        ${kpiBox("前 3 热销品占比", k.top3_concentration_pct != null ? fmtPct(k.top3_concentration_pct) : "待核", k.top3_concentration_pct != null ? "头部商品集中度" : "缺售后或无单品归属", "", "b", { badgeText: "集中度", badgeCls: "p-b" })}
        ${kpiBox("整体终端铺货率", fmtPct(k.overall_distribution_pct), `未铺货机会门店 ${k.opportunity_store_count} 家`, "", "g", { badgeText: `机会店 ${k.opportunity_store_count}`, badgeCls: "p-o" })}
        ${canSeeCost && k.missing_cost_sku_count !== undefined ? kpiBox("缺进价成本商品", `${k.missing_cost_sku_count} 个`, "缺成本处绝不按 0 估算", "", k.missing_cost_sku_count > 0 ? "y" : "g", { badgeText: k.missing_cost_sku_count > 0 ? "待补进价" : "成本齐全", badgeCls: k.missing_cost_sku_count > 0 ? "p-y" : "p-g" }) : kpiBox("权限范围", "不含进价成本", "当前岗位不展示进价与毛利", "", "n")}
      </div>
      ${sec("02", "热销贡献与铺货四象限")}
      <div class="grid g2">
        ${card("热销商品贡献榜（ABC 分类）", '<div id="pr-pareto" class="ch"></div>', "蓝柱=TOP 12 净销 · 灰线=累计占比%")}
        ${card("核心商品贡献与铺货四象限", '<div id="pr-scatter" class="ch"></div>', "X=期间净销 · Y=铺货率 · 气泡=门店数", pqFoot)}
      </div>
      ${catCardHtml}
      ${sec("03", "商品动销明细与机会门店", "点选小卡快速钻取对应分类单品")}
      ${abcCafHtml}
      <div>${card("商品动销明细表（近7日 vs 期间日均）", `${toggleHtml}<div class="tw"><table class="sticky-col"><thead><tr><th>商品名称</th><th>品类</th><th>ABC</th><th>净销售额</th><th>销售占比</th><th>有单店</th><th>铺货率</th><th>近7日/期间日均</th>${hasGp ? "<th>毛利一</th><th>毛利率</th>" : ""}<th>归因</th></tr></thead><tbody id="pr-sku-tbody">${skuRows}</tbody></table></div>`, skuMissingCostHint)}</div>
      <div class="grid g2" style="margin-top:14px">
        ${card("铺货机会门店（未开单 + 缺主力 A 品）", `<div class="tw"><table class="tbl-compact"><thead><tr><th>门店 / 缺品线索</th><th class="l">线路</th><th>历史规模</th><th>机会</th></tr></thead><tbody>${oppRows || '<tr><td colspan="4" class="l">全部门店已铺齐主力商品</td></tr>'}</tbody></table></div>`, oppMeta, oppFootHtml)}
        ${card(prHeatTitle, '<div id="pr-heat" class="ch"></div>', prHeatMeta)}
      </div>
    `;
  }

  function mountProductsCharts(env) {
    if (env.availability.status === "locked") return;
    const d = env.data;
    const items = d.sku_items || [];
    const hasGp = canSeeDemoFinance() && items.some((x) => x.gross_profit_one_cents != null);
    const hasPos = items.some((x) => x.net_sales_cents != null && Number(x.net_sales_cents) > 0);
    C.pareto($("pr-pareto"), { rows: d.pareto || [], height: 340 });

    const pq = d.product_quadrant || {};
    const useNetX = pq.x_metric === "net_sales_cents";
    const renderProductScatter = () => {
      const qItems = pq.items || [];
      const filteredQ = (!state.showZeroSkus && hasPos)
        ? qItems.filter((x) => x.net_sales_cents == null || Number(x.net_sales_cents) !== 0)
        : qItems;
      const sc = filteredQ.map((x) => ({
        label: x.product_name || x.sku,
        fullLabel: x.product_name || x.sku,
        subtitle: [
          x.base_category ? `品类：${x.base_category}` : "",
          x.ordered_terminals != null ? `有单门店：${x.ordered_terminals} 家` : "",
          x.share_pct != null ? `占总销：${fmtPct(x.share_pct)}` : "",
        ].filter(Boolean).join(" · "),
        x: useNetX ? x.net_sales_cents : x.share_pct,
        y: x.distribution_pct,
        size: x.ordered_terminals,
        quadrant: x.quadrant,
      }));
      C.scatterQuadrant($("pr-scatter"), {
        rows: sc.filter((x) => x.x != null && x.y != null),
        xMedian: pq.x_median,
        yMedian: pq.y_median,
        xLabel: useNetX ? "期间净销售额" : "销售占比(%)",
        yLabel: "终端铺货率(%)",
        formatX: useNetX ? C.fmtYuan : (v) => fmtPct(v),
        formatY: (v) => fmtPct(v),
        quadLabels: ["核心主力品", "高铺低占品", "集中高单品", "长尾待核品"],
        height: 340,
      });
    };
    renderProductScatter();

    const useTrendHeat =
      d.heatmap_mode !== "dimension" &&
      d.sku_trend_heatmap &&
      Array.isArray(d.sku_trend_heatmap.rows) &&
      d.sku_trend_heatmap.rows.length > 0;
    if (useTrendHeat) {
      C.heatmap($("pr-heat"), {
        cols: d.sku_trend_heatmap.cols || [],
        rows: d.sku_trend_heatmap.rows || [],
      });
    } else {
      const rawCols = d.heatmap_col_labels && d.heatmap_col_labels.length ? d.heatmap_col_labels : d.heatmap_cols || [];
      const rawRows = filterZeroHeatmapRows(d.heatmap_rows || d.category_sku_heatmap || []);
      const maxCols = 6;
      const heatCols = rawCols.length > maxCols ? rawCols.slice(0, maxCols) : rawCols;
      const heatRows = rawCols.length > maxCols
        ? rawRows.map((r) => ({
            ...r,
            values_cents: Array.isArray(r.values_cents) ? r.values_cents.slice(0, maxCols) : r.values_cents,
            values: Array.isArray(r.values) ? r.values.slice(0, maxCols) : r.values,
          }))
        : rawRows;
      C.heatmap($("pr-heat"), { cols: heatCols, rows: heatRows });
    }

    const bindAttrBtns = () => {
      document.querySelectorAll(".btn-sku-attr").forEach((b) => {
        b.addEventListener("click", () => openAttributionDrawer(b.dataset.sku, b.dataset.name));
      });
    };
    bindAttrBtns();

    const refreshSkuRows = () => {
      const tbody = $("pr-sku-tbody");
      if (tbody) {
        tbody.innerHTML = buildProductSkuRowsHtml(items, hasGp, state.showZeroSkus, state.prodAbcFilter, state.prodCatFilter);
        bindAttrBtns();
      }
      const strip = $("pr-caf-strip");
      if (strip && typeof strip.querySelectorAll === "function") {
        strip.querySelectorAll("button[data-pr-abc]").forEach((b) => {
          const isAll = b.dataset.prAbc === "all";
          const active = isAll
            ? state.prodAbcFilter === "all" && state.prodCatFilter === "all"
            : state.prodAbcFilter === b.dataset.prAbc;
          if (b.classList) b.classList.toggle("on", active);
        });
        strip.querySelectorAll("button[data-pr-cat]").forEach((b) => {
          if (b.classList) b.classList.toggle("on", state.prodCatFilter === b.dataset.prCat);
        });
      }
    };

    const cafStrip = $("pr-caf-strip");
    if (cafStrip && typeof cafStrip.querySelectorAll === "function") {
      cafStrip.querySelectorAll("button[data-pr-abc]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const v = btn.dataset.prAbc || "all";
          state.prodAbcFilter = v;
          if (v === "all") state.prodCatFilter = "all";
          refreshSkuRows();
        });
      });
      cafStrip.querySelectorAll("button[data-pr-cat]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const v = btn.dataset.prCat || "all";
          state.prodCatFilter = state.prodCatFilter === v ? "all" : v;
          refreshSkuRows();
        });
      });
    }

    const toggleBtn = $("btn-toggle-zero-sku");
    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => {
        state.showZeroSkus = !state.showZeroSkus;
        refreshSkuRows();
        const zeroCount = items.filter((x) => x.net_sales_cents != null && Number(x.net_sales_cents) === 0).length;
        toggleBtn.classList.toggle("on", state.showZeroSkus);
        toggleBtn.textContent = state.showZeroSkus
          ? `仅看有动销品（隐藏 ${zeroCount} 个 0 动销品）`
          : `显示 0 动销 / 滞销品（已隐藏 ${zeroCount} 品）`;
        renderProductScatter();
      });
    }
    document.querySelectorAll("[data-goto]").forEach((el) => {
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        goTab(el.dataset.goto);
      });
    });
  }

  function buildEfficiencyRepRowsHtml(reps, hasGp, showAll, query, hasFacts = true) {
    const q = String(query || "").trim().toLowerCase();
    const matched = q
      ? reps.filter((r) => String(r.rep_name || r.rep_user_id || "").toLowerCase().includes(q))
      : reps;
    const shown = showAll || q ? matched : matched.slice(0, 50);
    const colSpan = 11 + (hasFacts ? 1 : 0) + (hasGp ? 2 : 0);
    if (!shown.length) {
      return `<tr><td colspan="${colSpan}" class="l">暂无匹配的业务员记录</td></tr>`;
    }
    return shown
      .map((r) => {
        const noOrders = !r.order_count;
        const retCell = noOrders && r.return_rate_pct == null ? "—" : fmtPct(r.return_rate_pct);
        const gpValCell = r.gross_profit_one_cents != null
          ? C.fmtYuan(r.gross_profit_one_cents)
          : (noOrders ? "—" : "毛利待核");
        const gpRateCell = noOrders && r.gross_margin_one_pct == null ? "—" : fmtPct(r.gross_margin_one_pct);
        return `<tr><td><b>${esc(r.rep_name || r.rep_user_id)}</b></td><td>${r.managed_terminals}</td><td>${r.ordered_terminals}</td><td>${fmtPct(r.terminal_open_rate_pct)}</td><td>${r.new_stores}/${r.active_stores}/${r.silent_stores}/${r.churn_risk_stores}</td><td><b>${C.fmtYuan(r.net_sales_cents)}</b></td><td>${r.order_count}</td><td>${r.avg_order_value_cents != null ? C.fmtYuan(r.avg_order_value_cents) : "—"}</td><td>${r.avg_store_output_cents != null ? C.fmtYuan(r.avg_store_output_cents) : "—"}</td><td>${r.active_skus}</td><td>${retCell}</td>${hasFacts ? `<td>${r.verified_fact_count}</td>` : ""}${hasGp ? `<td>${gpValCell}</td><td>${gpRateCell}</td>` : ""}</tr>`;
      })
      .join("");
  }

  function renderEfficiency(env) {
    if (env.availability.status === "locked") return missBox("业务员人效", env.availability);
    const d = env.data;
    if (d.scope === "order_taker_derived") {
      const tk = d.team_kpi || {};
      const reps = d.rep_rows || [];
      const canSeeCost = canSeeDemoFinance();
      const hasGp = canSeeCost && reps.some((r) => r.gross_profit_one_cents != null);
      const missingCostTag = canSeeCost && !hasGp && reps.some((r) => r.gross_profit_one_cents !== undefined) ? " · 未接进价" : "";
      const otRankSub = reps.length > 15 ? `开单销售额 Top 15（共 ${reps.length} 位）` : "开单销售额";
      const otShown = reps.slice(0, 100);
      const otRows = otShown
        .map(
          (r) =>
            `<tr><td><b>${esc(r.rep_name || r.rep_user_id)}</b></td><td><b>${C.fmtYuan(r.gross_sales_cents)}</b></td><td>${r.order_count}</td><td>${r.ordered_terminals}</td><td>${r.active_skus}</td><td>${r.avg_order_cents != null ? C.fmtYuan(r.avg_order_cents) : "—"}</td><td>${r.avg_store_output_cents != null ? C.fmtYuan(r.avg_store_output_cents) : "—"}</td>${hasGp ? `<td>${r.gross_profit_one_cents != null ? C.fmtYuan(r.gross_profit_one_cents) : "—"}</td><td>${r.gross_margin_one_pct != null ? fmtPct(r.gross_margin_one_pct) : "—"}</td>` : ""}</tr>`,
        )
        .join("");
      return `
        ${sec("01", "团队开单产出概览（按销售单开单人统计）")}
        <div class="grid g4">
          ${kpiBox("参与开单人数", `${tk.active_rep_count || 0} 人`, "按销售单开单人统计", "", "b")}
          ${kpiBox("期间团队净销售", fmtYuanOrPending(tk.team_net_sales_cents), tk.team_gross_sales_cents != null ? `退前开单 ${C.fmtYuan(tk.team_gross_sales_cents)}` : "未接完整售后", "", "b")}
          ${kpiBox("有效开单笔数", `${tk.valid_order_count || 0} 单`, "已确认销售单", "", "g")}
          ${kpiBox("覆盖有单门店", `${tk.active_store_count || 0} 家`, "产生开单的门店", "", "g")}
        </div>
        ${sec("02", "开单人产出四象限与排行")}
        <div class="grid g2">
          ${card("开单人产出四象限（覆盖门店 × 开单金额）", '<div id="ef-quad" class="ch"></div>', "气泡大小=动销品数")}
          ${card("开单人销售额排行", '<div id="ef-rank" class="ch"></div>', otRankSub)}
        </div>
        <div style="margin-top:14px">${card("开单人产出明细表", `<div class="tw"><table class="sticky-col"><thead><tr><th>开单人</th><th>开单销售额</th><th>订单数</th><th>覆盖门店</th><th>动销品数</th><th>单均金额</th><th>店均产出</th>${hasGp ? "<th>毛利一</th><th>毛利率</th>" : ""}</tr></thead><tbody>${otRows || '<tr><td colspan="7" class="l">暂无开单记录</td></tr>'}</tbody></table></div>`, `共 ${reps.length} 位${missingCostTag} · 补片区管辖表后升级完整考核`)}</div>
      `;
    }
    if (d.scope === "self") {
      const s = d.self_kpi || {};
      const wkRows = (d.weekly_matrix || []).map((r) => `<tr><td>${esc(r.name)}</td>${(r.values_cents || []).map((v) => `<td>${C.fmtYuan(v)}</td>`).join("")}<td><b>${C.fmtYuan(r.total_cents)}</b></td></tr>`).join("");
      return `
        <div class="verdict"><div class="verdict-body"><div class="lb">我的负责门店业绩</div><div class="tx">仅展示您本人负责管辖门店的经营产出。</div></div><span class="pill p-b">本人视角</span></div>
        <div class="grid g4">
          ${kpiBox("本人净销售额", C.fmtYuan(s.net_sales_cents), `有效订单 ${s.order_count || 0} 单`, "", "b")}
          ${kpiBox("终端开单率", fmtPct(s.terminal_open_rate_pct), `有单 ${s.ordered_terminals || 0} / 管辖 ${s.managed_terminals || 0} 家`, "", "g")}
          ${kpiBox("单店平均产值", s.avg_store_output_cents != null ? C.fmtYuan(s.avg_store_output_cents) : "待核", `动销 ${s.active_skus || 0} 品 · 退货率 ${fmtPct(s.return_rate_pct)}`, "", "b")}
          ${kpiBox("门店结构 / 已核跟进", `新${s.new_stores || 0} · 活${s.active_stores || 0} · 沉${s.silent_stores || 0}`, `已核现场记录 ${s.verified_fact_count || 0} 条`, "", "y")}
        </div>
        ${card("本人自然周产出趋势", `<div class="tw"><table><thead><tr><th>业务员</th>${(d.week_labels || []).map((w) => `<th>${esc(w)}</th>`).join("")}<th>合计</th></tr></thead><tbody>${wkRows || '<tr><td colspan="3">暂无周数据</td></tr>'}</tbody></table></div>`)}
      `;
    }

    const tk = d.team_kpi || {};
    const reps = d.rep_rows || [];
    const canSeeCost = canSeeDemoFinance();
    const hasGp = canSeeCost && reps.some((r) => r.gross_profit_one_cents != null);
    const hasFacts = reps.some((r) => (r.verified_fact_count || 0) > 0);
    const rankTotal = (d.ranking || []).length;
    const rankSub = rankTotal > 15 ? `按净销售额 Top 15（共 ${rankTotal} 位业务员）` : "按净销售额排序";
    const heatTotal = (d.weekly_matrix || []).length;
    const heatSub = heatTotal > 20 ? `按净销售额 Top 20（共 ${heatTotal} 位活跃业务员）` : "按净销售额排序";
    const repBarHtml =
      reps.length > 50
        ? `<div class="tbl-bar"><span>当前展示 <b id="ef-rep-shown">${state.showAllReps ? reps.length : 50}</b> / ${reps.length} 位业务员</span><div style="display:flex;gap:8px;align-items:center"><input id="ef-rep-filter" type="search" placeholder="筛选业务员编号/姓名…" style="padding:4px 8px;border:1px solid #cbd5e1;border-radius:6px;font-size:12px"><button type="button" id="btn-toggle-all-reps" class="tbl-toggle${state.showAllReps ? " on" : ""}">${state.showAllReps ? "收起至 Top 50" : `展开全部 ${reps.length} 位业务员`}</button></div></div>`
        : "";
    const tableRows = buildEfficiencyRepRowsHtml(reps, hasGp, state.showAllReps, "", hasFacts);

    const streakMap = {};
    (d.weekly_matrix || []).forEach((wm) => {
      streakMap[wm.name] = Number(wm.consecutive_drop_weeks || 0);
    });
    const repPaceHtml = reps
      .slice(0, 8)
      .map((r) => {
        const nm = r.rep_name || r.rep_user_id;
        const openRaw = r.terminal_open_rate_pct;
        const retRaw = r.return_rate_pct;
        const openPct = openRaw == null ? null : Number(openRaw);
        const streak = streakMap[nm] || 0;
        const retP = retRaw == null ? null : Number(retRaw);
        const badge =
          streak >= 2
            ? `<span class="pill p-r">连降 ${streak} 周</span>`
            : openPct == null || retP == null
              ? `<span class="pill p-n">数据待核</span>`
              : openPct < 70
                ? `<span class="pill p-o">开单率偏低</span>`
                : retP > 5
                  ? `<span class="pill p-o">退货 ${fmtPct(retP)}</span>`
                  : `<span class="pill p-g">节奏稳健</span>`;
        const col = openPct == null ? "#94a3b8" : openPct >= 80 ? "#1f9d55" : openPct >= 60 ? "#2f6fde" : "#e8780c";
        const barWidth = openPct == null ? 0 : Math.max(4, Math.min(100, openPct));
        return `
          <div class="ef-side-item">
            <div class="ef-side-top"><b>${esc(nm)}</b>${badge}</div>
            <div class="ef-side-bar"><i style="width:${barWidth.toFixed(1)}%;background:${col}"></i></div>
            <div class="ef-side-meta">
              <span>开单率 <b>${fmtPct(openPct)}</b>（${r.ordered_terminals}/${r.managed_terminals} 店）</span>
              <span>店均 <b>${r.avg_store_output_cents != null ? C.fmtWan(r.avg_store_output_cents) : "—"}</b></span>
            </div>
          </div>
        `;
      })
      .join("");

    const topRep = reps[0];
    const lowRep = reps.length > 1 ? reps[reps.length - 1] : null;
    const efHeatSo = topRep
      ? `<b>周度产出洞察</b>：领跑业务员 <b>${esc(topRep.rep_name || topRep.rep_user_id)}</b> 累计净销 <b>${C.fmtWan(topRep.net_sales_cents)}</b>` +
        (lowRep ? `，末位 <b>${esc(lowRep.rep_name || lowRep.rep_user_id)}</b> 净销 <b>${C.fmtWan(lowRep.net_sales_cents)}</b>（开单率 ${fmtPct(lowRep.terminal_open_rate_pct)}），建议结合右侧开单率定向辅导。` : "。")
      : "";

    return `
      ${sec("01", "团队人效核心指标", "共管门店独立核算 · 团队总额严格去重")}
      <div class="grid g4">
        ${kpiBox("在岗业务员 / 团队净销", `${tk.active_rep_count}`, `去重总额 ${fmtMoneyText(tk.team_net_sales_cents)}`, "", "b", { rawValHtml: `${esc(tk.active_rep_count)}<span class="unit">人</span>`, badgeText: `净销 ${fmtMoneyText(tk.team_net_sales_cents)}`, badgeCls: "p-b" })}
        ${moneyKpiBox("人均净销售额", tk.avg_net_sales_per_rep_cents, `人均订单 ${tk.avg_orders_per_rep} 单 · 人均管店 ${tk.avg_terminals_per_rep} 家`, "", "b", { badgeText: `人均 ${tk.avg_orders_per_rep} 单`, badgeCls: "p-p" })}
        ${kpiBox("团队终端开单率", fmtPct(tk.team_terminal_open_rate_pct), `单店产出 ${tk.avg_store_output_cents != null ? fmtMoneyText(tk.avg_store_output_cents) : "待核"} · 共管店 ${tk.shared_terminal_count} 家`, "", "g", { badgeText: "开单达成", badgeCls: "p-g" })}
        ${canSeeCost && tk.team_gross_profit_one_cents !== undefined ? moneyKpiBox("人均已核毛利一", tk.avg_gross_profit_one_per_rep_cents, tk.team_gross_profit_one_cents != null ? `团队毛利一 ${fmtMoneyText(tk.team_gross_profit_one_cents)}` : `全部 ${tk.missing_cost_rows || 0} 行缺成本`, "", "y", { badgeText: tk.team_gross_profit_one_cents != null ? "已核成本" : "缺成本", badgeCls: tk.team_gross_profit_one_cents != null ? "p-g" : "p-n" }) : kpiBox("人均新开店", `${tk.avg_new_stores_per_rep} 家`, "当前岗位不展示进价与毛利", "", "n")}
      </div>
      ${sec("02", "人效四象限与排行")}
      <div class="grid g2">
        ${card("业务员人效四象限（管辖门店 × 净销售额）", '<div id="ef-quad" class="ch"></div>', "气泡大小=动销品数")}
        ${card("业务员净销售排行", '<div id="ef-rank" class="ch"></div>', rankSub)}
      </div>
      <div class="grid g12" style="margin-top:14px">
        ${card("业务员 × 自然周产出矩阵", '<div id="ef-heat" class="ch"></div>', heatSub, "", efHeatSo)}
        ${card("业务员开单率与周度掉单诊断", `<div class="ef-side-list">${repPaceHtml || '<p class="sub">暂无业务员记录</p>'}</div>`, "按开单率与连降周数自动标注")}
      </div>
      <div style="margin-top:14px">${card("业务员人效明细表", `${repBarHtml}<div class="tw"><table class="sticky-col"><thead><tr><th>业务员</th><th>管辖店</th><th>有单店</th><th>开单率</th><th>新/活/沉/流</th><th>净销售额</th><th>订单数</th><th>客单价</th><th>单店产值</th><th>动销品</th><th>退货率</th>${hasFacts ? "<th>已核跟进</th>" : ""}${hasGp ? "<th>毛利一</th><th>毛利率</th>" : ""}</tr></thead><tbody id="ef-rep-tbody">${tableRows}</tbody></table></div>`, "共管门店独立核算、团队总额严格去重")}</div>
    `;
  }

  function mountEfficiencyCharts(env) {
    if (env.availability.status === "locked" || env.data.scope === "self") return;
    const d = env.data;
    const q = d.quadrant || {};
    if (d.scope === "order_taker_derived") {
      C.scatterQuadrant($("ef-quad"), {
        rows: (q.items || []).map((r) => ({
          label: r.rep_name || r.rep_user_id,
          x: r.ordered_terminals,
          y: r.gross_sales_cents,
          size: r.active_skus,
          quadrant: r.quadrant,
        })),
        xMedian: q.x_median,
        yMedian: q.y_median,
        xLabel: "覆盖有单门店数",
        yLabel: "期间开单销售额",
        quadLabels: ["高产稳健开单人", "大单集中开单人", "广覆待提开单人", "起步跟进开单人"],
        formatY: C.fmtYuan,
        height: 360,
      });
      C.hbar($("ef-rank"), {
        rows: (d.rep_rows || []).slice(0, 15).map((r) => ({
          label: r.rep_name || r.rep_user_id,
          value: r.gross_sales_cents,
        })),
        height: 360,
        maxBars: 15,
      });
      return;
    }
    C.scatterQuadrant($("ef-quad"), {
      rows: (q.items || []).map((r) => ({
        label: r.rep_name || r.rep_user_id,
        x: r.managed_terminals,
        y: r.net_sales_cents,
        size: r.active_skus,
        quadrant: r.quadrant,
      })),
      xMedian: q.x_median,
      yMedian: q.y_median,
      xLabel: "管辖门店数",
      yLabel: "期间净销售额",
      quadLabels: ["高产标杆", "深耕挖潜", "广覆低产", "待辅导"],
      formatY: C.fmtYuan,
      height: 360,
    });
    C.hbar($("ef-rank"), {
      rows: (d.ranking || []).slice(0, 15).map((r) => ({
        label: r.rep_name || r.rep_user_id,
        value: r.net_sales_cents,
      })),
      height: 360,
      maxBars: 15,
    });
    C.heatmap($("ef-heat"), {
      cols: d.week_labels || [],
      rows: (d.weekly_matrix || []).slice(0, 20),
      showTotal: true,
      showColTotals: true,
    });

    const reps = d.rep_rows || [];
    const hasGp = canSeeDemoFinance() && reps.some((r) => r.gross_profit_one_cents != null);
    const hasFacts = reps.some((r) => (r.verified_fact_count || 0) > 0);
    const repToggle = $("btn-toggle-all-reps");
    const repFilter = $("ef-rep-filter");
    const updateRepTable = () => {
      const tbody = $("ef-rep-tbody");
      const query = repFilter ? repFilter.value : "";
      if (tbody) {
        tbody.innerHTML = buildEfficiencyRepRowsHtml(reps, hasGp, state.showAllReps, query, hasFacts);
      }
      const shownEl = $("ef-rep-shown");
      if (shownEl) {
        const qStr = String(query || "").trim().toLowerCase();
        const cnt = qStr
          ? reps.filter((r) => String(r.rep_name || r.rep_user_id || "").toLowerCase().includes(qStr)).length
          : state.showAllReps
            ? reps.length
            : Math.min(50, reps.length);
        shownEl.textContent = String(cnt);
      }
    };
    if (repToggle) {
      repToggle.addEventListener("click", () => {
        state.showAllReps = !state.showAllReps;
        repToggle.classList.toggle("on", state.showAllReps);
        repToggle.textContent = state.showAllReps ? "收起至 Top 50" : `展开全部 ${reps.length} 位业务员`;
        updateRepTable();
      });
    }
    if (repFilter) {
      repFilter.addEventListener("input", updateRepTable);
    }
  }

  function maskPreviewVal(key, val) {
    if (val == null) return "-";
    const s = String(val);
    if (/amount|cents|price|total|金额|单价/i.test(String(key))) return "已脱敏金额";
    if (/customer|name|客户|门店/i.test(String(key)) && s.length > 2) {
      return `${s.slice(0, 1)}***${s.slice(-1)}`;
    }
    return s.length > 24 ? `${s.slice(0, 12)}…${s.slice(-4)}` : s;
  }

  function renderMaskedSamplesTable(samples) {
    const list = Array.isArray(samples) ? samples : [];
    if (!list.length) return '<p class="sub" style="margin:8px 0">暂无抽样预览条目。</p>';
    const cols = [];
    list.slice(0, 5).forEach((item) => {
      if (item && typeof item === "object") {
        Object.keys(item).forEach((k) => {
          if (cols.length < 5 && !cols.includes(k)) cols.push(k);
        });
      }
    });
    if (!cols.length) {
      return `<p class="sub" style="margin:8px 0">共抽样 ${list.length} 条记录（已脱敏保护）。</p>`;
    }
    const rowsHtml = list
      .slice(0, 8)
      .map(
        (item) =>
          `<tr>${cols.map((c) => `<td>${esc(maskPreviewVal(c, item && item[c]))}</td>`).join("")}</tr>`,
      )
      .join("");
    return `<div class="tw" style="margin:10px 0"><table><thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>${rowsHtml}</tbody></table></div><p class="sub">注：演示保护已自动脱敏客户名与金额明细，共命中 ${list.length} 条样本。</p>`;
  }

  const orderModels = {
    "deepseek-flash": "DeepSeek Flash",
    "deepseek-v4-pro": "DeepSeek Pro",
  };

  function renderOrderPanel() {
    const boot = state.boot;
    if (isDemoContext() || !boot || boot.read_only_token || !["boss", "admin"].includes(boot.role)) return "";
    return card("整批订单分析", `
      <div id="oa-panel">
        <div class="tbl-bar">
          <button id="oa-open" type="button" class="btn-ghost btn-sm">选择订单批次</button>
          <span>复核导入时的全部订单，忽略看板筛选。仅在本页显示结果，不改账、不写回 ERP。</span>
        </div>
        <div id="oa-choices" hidden>
          <div class="mb-add-row">
            <label class="mb-field">导入批次<select id="oa-batch" autocomplete="off"></select></label>
            <label class="mb-field">DeepSeek 模型<select id="oa-model" autocomplete="off">
              <option value="">请选择模型</option>
              <option value="deepseek-flash">DeepSeek Flash · 自费</option>
              <option value="deepseek-v4-pro">DeepSeek Pro · 自费</option>
            </select></label>
            <button id="oa-preview" type="button" class="btn-primary btn-sm">预览本批范围与费用</button>
          </div>
        </div>
        <div id="oa-status" class="sub" role="status"></div>
        <div id="oa-detail"></div>
      </div>`, "可选 · 自有 DeepSeek 账号逐批付费");
  }

  function renderOrderResults(box, data) {
    const usage = data.usage || {};
    const partial = data.analyzed < data.items;
    const usageText = usage.requests != null
      ? ` · 已请求 ${esc(usage.requests)} 次` : "";
    box.innerHTML = `
      <div class="dh-box">
        <div class="dh-box-t">批次 #${esc(data.batch_id)} · ${esc(orderModels[data.model])} · ${esc(data.orders)} 单
          · 已分析 ${esc(data.analyzed)} / ${esc(data.items)} 项 · 待复核 ${esc(data.review)} 项${usageText}</div>
        <div class="sub">${partial ? "本批可能已产生费用，用量不完整，请先核实 DeepSeek 账单。" : "实际费用以 DeepSeek 账单为准。"}重新预览并确认付费会再次计费。</div>
      </div>
      <div class="tbl-bar">
        <input id="oa-filter" type="search" placeholder="搜索单号、分类或原因" aria-label="搜索单号、分类或原因">
        <label><input id="oa-review" type="checkbox"> 只看待复核</label>
        <button id="oa-prev" type="button" class="btn-ghost btn-sm">上一页</button>
        <span id="oa-page" role="status"></span>
        <button id="oa-next" type="button" class="btn-ghost btn-sm">下一页</button>
      </div>
      <div class="tw"><table><thead><tr><th>单号</th><th>行</th><th>建议分类</th><th>模型标记</th><th>复核</th><th class="l">原因</th></tr></thead><tbody id="oa-rows"></tbody></table></div>`;
    const search = box.querySelector("#oa-filter");
    const review = box.querySelector("#oa-review");
    const prev = box.querySelector("#oa-prev");
    const next = box.querySelector("#oa-next");
    const size = 25;
    let page = 0;
    let rows = data.results;
    function draw() {
      const pages = Math.max(1, Math.ceil(rows.length / size));
      prev.disabled = page === 0;
      next.disabled = page + 1 >= pages;
      box.querySelector("#oa-page").textContent = `${rows.length} 项 · 第 ${page + 1} / ${pages} 页`;
      box.querySelector("#oa-rows").innerHTML = rows.slice(page * size, (page + 1) * size).map((r) =>
        `<tr><td>${esc(r.doc_no)}</td><td>${esc(r.line)}</td><td>${esc(r.kind)}</td><td>${esc(r.flag)}</td>
         <td>${r.review ? '<span class="pill p-o">待复核</span>' : "—"}</td>
         <td class="l">${esc(r.reasons.join("、") || "—")}</td></tr>`).join("") || '<tr><td colspan="6">没有匹配项</td></tr>';
    }
    function filter() {
      const term = search.value.trim().toLowerCase();
      rows = data.results.filter((r) => (!review.checked || r.review) &&
        (!term || [r.doc_no, r.kind, r.flag, ...r.reasons].join(" ").toLowerCase().includes(term)));
      page = 0;
      draw();
    }
    search.addEventListener("input", filter);
    review.addEventListener("change", filter);
    prev.addEventListener("click", () => { page--; draw(); });
    next.addEventListener("click", () => { page++; draw(); });
    draw();
  }

  function mountOrderPanel() {
    const panel = $("oa-panel");
    if (!panel) return;
    const base = "/api/workbench/order-analysis/";
    const open = panel.querySelector("#oa-open");
    const batch = panel.querySelector("#oa-batch");
    const model = panel.querySelector("#oa-model");
    const preview = panel.querySelector("#oa-preview");
    const status = panel.querySelector("#oa-status");
    const box = panel.querySelector("#oa-detail");
    let options;
    function select() {
      box.textContent = "";
      const valid = Object.prototype.hasOwnProperty.call(orderModels, model.value);
      status.textContent = options.cloud_error || (valid
        ? "使用本企业的 DeepSeek 密钥。预览不外发，逐批确认后才提交。"
        : "请选择模型。预览不外发，也不收费。");
      preview.disabled = !!options.cloud_error || !batch.value || !valid;
    }
    function lock(busy) {
      batch.disabled = model.disabled = preview.disabled = busy;
    }
    open.addEventListener("click", async () => {
      open.disabled = true;
      status.textContent = "正在读取本机批次…";
      try {
        options = await API.get(base + "batches");
        if (!options.batches.length) {
          status.textContent = "本机暂无包含订单的导入批次。";
          open.disabled = false;
          return;
        }
        batch.innerHTML = '<option value="">请选择批次</option>' + options.batches.map((b) =>
          `<option value="${esc(b.batch_id)}">#${esc(b.batch_id)} · ${esc(b.cutoff)} · ${esc(b.orders)} 单 / ${esc(b.lines)} 行</option>`).join("");
        model.value = "";
        open.remove();
        panel.querySelector("#oa-choices").hidden = false;
        select();
      } catch (err) {
        status.textContent = err.message;
        open.disabled = false;
      }
    });
    batch.addEventListener("change", select);
    model.addEventListener("change", select);
    preview.addEventListener("click", async () => {
      if (preview.disabled) return;
      const choice = { batch_id: Number(batch.value), model: model.value };
      box.textContent = "";
      status.textContent = "正在本机核对批次…";
      lock(true);
      try {
        const p = await API.post(base + "preview", choice);
        if (p.model !== choice.model || p.batch_id !== choice.batch_id || !p.confirmation ||
            !p.disclosure || !p.estimated_cny || !p.requests || !p.price_note) {
          throw new Error("预览信息不完整，请重新选择批次。");
        }
        status.textContent = "";
        box.innerHTML = `
          <div class="dh-box">
            <div class="dh-box-t">批次 #${esc(p.batch_id)} · ${esc(orderModels[p.model])} · ${esc(p.orders)} 单 / ${esc(p.lines)} 行 · 共 ${esc(p.items)} 项</div>
            <p>${esc(p.disclosure)}</p>
            <p><b>预计 ¥${esc(p.estimated_cny)} · ${esc(p.requests)} 次请求</b> · ${esc(p.price_note)}</p>
            <p>同一批次重新预览并确认后会再次计费。</p>
            <label><input id="oa-consent" type="checkbox" autocomplete="off"> 我同意将本批上述数据发给 DeepSeek，并承担本次 API 费用</label>
            <div class="wb-inline-bar">
              <button id="oa-cancel" type="button" class="btn-ghost btn-sm">取消</button>
              <button id="oa-run" type="button" class="btn-primary btn-sm" disabled>确认付费并分析本批</button>
            </div>
          </div>`;
        const run = box.querySelector("#oa-run");
        const consent = box.querySelector("#oa-consent");
        consent.addEventListener("change", () => { run.disabled = !consent.checked; });
        box.querySelector("#oa-cancel").addEventListener("click", select);
        run.addEventListener("click", async () => {
          if (run.disabled || !run.isConnected || !consent.checked ||
              p.model !== model.value || p.batch_id !== Number(batch.value)) return;
          run.disabled = true;
          lock(true);
          box.textContent = "";
          status.textContent = "正在分析全部订单，请保留当前页面，勿重复提交。";
          try {
            // 大批次预留逐块请求时间，浏览器定时器上限为有符号 32 位。
            const workMs = p.requests * 90000;
            const timeoutMs = Math.min(2147483647, Math.max(3600000, workMs + 180000));
            const result = await API.post(base + "run", {
              ...choice, confirmation: p.confirmation, confirm_payment: true,
            }, undefined, { timeoutMs });
            status.textContent = "";
            renderOrderResults(box, result);
          } catch (err) {
            const reason = err.status ? err.message : "未收到完整结果。";
            status.textContent = `${reason} 本批可能已产生费用，用量可能不完整，请先核实 DeepSeek 账单。`;
          } finally {
            lock(false);
          }
        });
      } catch (err) {
        status.textContent = err.message;
      } finally {
        lock(false);
      }
    });
  }

  function renderDataOntology(env) {
    if (env.availability.status === "locked") return missBox("数据健康", env.availability);
    const d = env.data;
    const k = d.kpi || {};
    const tabs = (state.boot && state.boot.tabs) || [];
    const activeTabCnt = tabs.filter((t) => t.status !== "locked").length;
    const contracts = d.table_contracts || [];
    const bizContracts = contracts.filter(
      (c) =>
        !String(c.table_name || "").startsWith("ont_") &&
        !String(c.table_name || "").startsWith("kb_") &&
        c.table_name !== "std_policies",
    );
    const connectedBiz = bizContracts
      .filter((c) => c.status === "已接入")
      .sort((a, b) => Number(b.row_count || 0) - Number(a.row_count || 0));
    const optionalBiz = bizContracts.filter((c) => c.status !== "已接入");
    const fmtBizRow = (c) =>
      `<tr><td><b>${esc(bizTableName(c.table_name))}</b></td><td>${esc(BIZ_STAGE_LABELS[c.stage] || c.stage)}</td><td><span class="pill ${c.status === "已接入" ? "p-g" : "p-n"}">${esc(c.status === "已接入" ? "已接入生效" : "可选扩展")}</span></td><td>${Number(c.row_count || 0).toLocaleString("zh-CN")}</td><td class="l">${esc(bizSanitizeText((c.affected_tabs || []).join("、")))}</td></tr>`;
    const connectedBizRows = connectedBiz.map(fmtBizRow).join("");
    const optionalBizRows = optionalBiz.map(fmtBizRow).join("");
    const bizListHtml = `
      <div class="tw">
        <table>
          <thead><tr><th>已接入的核心经营报表</th><th>所属阶段</th><th>状态</th><th>已入库行数</th><th class="l">点亮的看板视角</th></tr></thead>
          <tbody>${connectedBizRows || '<tr><td colspan="5" class="l">暂未接入业务报表</td></tr>'}</tbody>
        </table>
      </div>
      ${
        optionalBiz.length
          ? `<details class="rc-raw-fold" style="margin-top:12px">
               <summary>➕ 可选进阶扩展报表（${optionalBiz.length} 张 · 不影响当前已开通视角，按需补充即可解锁仓配/财务进阶分析）</summary>
               <div class="tw" style="margin-top:8px">
                 <table>
                   <thead><tr><th>进阶扩展报表</th><th>所属阶段</th><th>状态</th><th>行数</th><th class="l">补充后解锁视角</th></tr></thead>
                   <tbody>${optionalBizRows}</tbody>
                 </table>
               </div>
             </details>`
          : ""
      }
    `;
    const pendingHints = [];
    const pendingTableKeys = [];
    contracts.forEach((c) => {
      if (c.status !== "已接入" && BIZ_TABLE_SOURCE_HINT[c.table_name]) {
        const h = `<b>${esc(bizTableName(c.table_name))}</b>：${esc(BIZ_TABLE_SOURCE_HINT[c.table_name])}`;
        if (!pendingHints.includes(h)) pendingHints.push(h);
        if (!pendingTableKeys.includes(c.table_name)) pendingTableKeys.push(c.table_name);
      }
    });
    const bossGuideHtml = pendingHints.length
      ? pendingHints.slice(0, 6).map((h) => `<li>${h}</li>`).join("")
      : "<li>核心经营报表均已接入完成。</li>";
    const wbHealthBar = pendingTableKeys.length
      ? `<div class="wb-inline-bar"><span class="sub">导入路径：导出表格后直接发给你们自己的 <b>WorkBuddy</b>，由它按规范预检入库。</span><button type="button" class="btn-primary btn-sm" data-wb-open-guide="1" data-wb-title="剩余待开通经营报表" data-wb-tables="${esc(pendingTableKeys.slice(0, 6).join(","))}">📋 复制给 WorkBuddy 补表指令</button></div>`
      : "";
    const cRows = contracts
      .map(
        (c) =>
          `<tr><td><code>${esc(c.table_name)}</code> · ${esc(bizTableName(c.table_name))}</td><td>${esc(c.stage)}</td><td><span class="pill ${c.status === "已接入" ? "p-g" : "p-n"}">${esc(c.status)}</span></td><td>${c.row_count}</td><td class="l">${esc((c.affected_tabs || []).join("、"))}</td></tr>`,
      )
      .join("");
    const scStatusLabel = (st) => (st === "ready" ? "已开通" : st === "partial" ? "部分可用" : "待接入");
    const scRows = (d.scenarios || [])
      .map(
        (s) =>
          `<tr><td>${esc(s.title)}</td><td><span class="pill ${s.status === "ready" ? "p-g" : s.status === "partial" ? "p-o" : "p-n"}">${scStatusLabel(s.status)}</span></td><td>${s.legacy_url ? `<a href="${esc(s.legacy_url)}" class="doc-link">查看单据明细</a>` : "待补报表"}</td><td class="l">${esc(bizSanitizeText([...(s.missing_tables || []).map(bizTableName), ...(s.missing_dimensions || []).map((x) => BIZ_DIM_LABELS[x] || x), ...(s.notes || [])].join("；")) || "已齐全")}</td></tr>`,
      )
      .join("");
    const qRows = (d.quarantine_samples || [])
      .map(
        (q) =>
          `<tr><td>${esc(bizTableName(q.table_name))}</td><td>${esc(q.doc_no || q.natural_doc_key)}</td><td>${esc(q.source_sku || "-")}</td><td><span class="pill p-r">${esc(q.reason_code)}</span></td><td>${q.affected_amount_cents != null ? C.fmtYuan(q.affected_amount_cents) : "-"}</td></tr>`,
      )
      .join("");
    const connRows = (d.connectors || [])
      .map((cn) => {
        const badge = cn.mode === "local_mcp"
          ? (cn.token_valid ? '<span class="pill p-g">令牌有效</span>' : '<span class="pill p-o">待本机登录</span>')
          : (cn.amount_unit_verified ? '<span class="pill p-g">单位已核</span>' : '<span class="pill p-o">单位待核</span>');
        return `<tr><td><code>${esc(cn.name)}</code></td><td class="l">${esc(cn.display_name)}</td><td>${esc(cn.route)} / ${esc(cn.mode)}</td><td>${(cn.output_tables || []).length} 表</td><td>${badge}</td><td class="l"><code>${esc(cn.cli_hint || "")}</code></td></tr>`;
      })
      .join("");

    const bizTotalCnt = bizContracts.length || 1;
    const bizReadyPct = Math.round((connectedBiz.length / bizTotalCnt) * 100);
    const totalRowsIngested = connectedBiz.reduce((acc, c) => acc + Number(c.row_count || 0), 0);
    const allScenarios = d.scenarios || [];
    const readyScenarios = allScenarios.filter((s) => s.status === "ready").length;
    const ontCounts = d.ontology_counts || {};
    const dimTagsHtml = (d.dimensions || [])
      .map((dk) => `<span class="pill p-b">${esc(BIZ_DIM_LABELS[dk] || dk)}</span>`)
      .join(" ") || '<span class="pill p-n">暂未绑定自定义维度</span>';
    const healthScores = [
      {
        title: "核心报表接入率",
        val: `${bizReadyPct}%`,
        pct: bizReadyPct,
        col: bizReadyPct >= 90 ? "#1f9d55" : "#2f6fde",
        sub: `已生效 ${connectedBiz.length}/${bizTotalCnt} 张 · 累计 ${totalRowsIngested.toLocaleString("zh-CN")} 行`,
      },
      {
        title: "预置经营场景就绪",
        val: `${readyScenarios}/${allScenarios.length || 0}`,
        pct: allScenarios.length ? Math.round((readyScenarios / allScenarios.length) * 100) : 100,
        col: readyScenarios === allScenarios.length ? "#1f9d55" : "#2f6fde",
        sub: readyScenarios === allScenarios.length ? "全场景数据链完整闭环" : "补齐对应报表/维度后自动解锁",
      },
      {
        title: "商品进价与效期完整度",
        val: (k.missing_cost_skus || 0) === 0 && (k.missing_expiry_snapshots || 0) === 0 ? "100%" : "待补齐",
        pct: (k.missing_cost_skus || 0) === 0 && (k.missing_expiry_snapshots || 0) === 0 ? 100 : 65,
        col: (k.missing_cost_skus || 0) === 0 && (k.missing_expiry_snapshots || 0) === 0 ? "#1f9d55" : "#e8780c",
        sub: `缺进价 ${k.missing_cost_skus || 0} 品 · 缺效期 ${k.missing_expiry_snapshots || 0} 条`,
      },
      {
        title: "账目口径与一致性巡检",
        val: d.lint && d.lint.ok && (k.quarantine_pending_rows || 0) === 0 ? "全部通过" : "有提醒",
        pct: d.lint && d.lint.ok && (k.quarantine_pending_rows || 0) === 0 ? 100 : 70,
        col: d.lint && d.lint.ok && (k.quarantine_pending_rows || 0) === 0 ? "#1f9d55" : "#e8780c",
        sub: `异常挂起 ${k.quarantine_pending_rows || 0} 行 · 校验报错 ${k.lint_errors_count || 0} 项`,
      },
    ];
    const healthScoreHtml = `
      <div class="dh-score-grid">
        ${healthScores
          .map(
            (item) => `
          <div class="dh-score-item">
            <div class="dh-score-hd"><span>${esc(item.title)}</span></div>
            <div class="dh-score-val" style="color:${item.col}">${esc(item.val)}</div>
            <div class="dh-score-bar"><i style="width:${Math.max(6, Math.min(100, item.pct))}%;background:${item.col}"></i></div>
            <div class="dh-score-sub">${esc(item.sub)}</div>
          </div>
        `,
          )
          .join("")}
      </div>
      <div class="dh-box">
        <div class="dh-box-t">已生效业务本体与连接器底座</div>
        <div class="dh-tag-row">
          ${dimTagsHtml}
          <span class="pill p-g">商品箱规 ${Number(ontCounts.ont_product_packs || 0)} 品</span>
          <span class="pill p-g">维度绑定 ${Number(ontCounts.ont_entity_dimension_bindings || 0)} 条</span>
          <span class="pill p-b">内置连接器 ${Number(k.registered_connectors_count || 0)} 套</span>
        </div>
        <div style="font-size:12px;color:var(--sub);line-height:1.7">
          净销售额严格扣减销退单、剔除赠品、红冲单自动反向抵减；缺进价商品一律标「待核」，绝不按 0 估算。
        </div>
      </div>
      <div class="dh-box" style="margin-bottom:0">
        <div class="dh-box-t">${pendingTableKeys.length ? "怎么继续补齐报表（交给 WorkBuddy 导入）" : "日常增量同步与口径维护（交给 WorkBuddy）"}</div>
        <ul style="padding-left:18px;font-size:12.5px;line-height:1.85;margin:0">${bossGuideHtml}</ul>
        ${
          wbHealthBar ||
          `<div class="wb-inline-bar"><span class="sub">后续只需把 ERP 新导出表格交给 <b>WorkBuddy</b>，自动增量去重入库并刷新看板。</span><button type="button" class="btn-ghost btn-sm" data-wb-open-guide="1" data-wb-title="日常增量更新 ERP 经营数据" data-wb-tables="std_sales_orders,std_sales_order_lines,std_inventory_snapshots">📋 复制增量同步指令</button></div>`
        }
      </div>
    `;

    return `
      ${sec("01", "经营数据健康概览")}
      <div class="grid g4">
        ${kpiBox("数据覆盖天数", `${k.history_days} 天`, `${(k.date_range && k.date_range[0]) || "—"} 至 ${(k.date_range && k.date_range[1]) || "—"}`, "", "b")}
        ${kpiBox("待核对异常单据", `${k.quarantine_pending_rows} 行`, k.quarantine_pending_amount_cents != null ? `涉及 ${C.fmtYuan(k.quarantine_pending_amount_cents)}` : "暂无异常金额", k.quarantine_pending_rows > 0 ? "warn" : "pos", k.quarantine_pending_rows > 0 ? "r" : "g")}
        ${kpiBox("缺进价成本商品", `${k.missing_cost_skus} 品`, `缺效期批次 ${k.missing_expiry_snapshots} 条 · 绝不按 0 估算`, "", k.missing_cost_skus > 0 ? "y" : "g")}
        ${kpiBox("已开通经营视角", `${activeTabCnt} / ${tabs.length}`, d.lint && d.lint.ok ? "账目核对校验正常" : `发现 ${k.lint_errors_count || 0} 项配置提醒`, d.lint && d.lint.ok ? "pos" : "warn", d.lint && d.lint.ok ? "g" : "o")}
      </div>
      ${renderOrderPanel()}
      ${sec("02", "业务报表接入进度与数据体检中心")}
      <div class="grid g12">
        ${card(`ERP 业务报表接入状态（已生效 ${connectedBiz.length} 张）`, bizListHtml, optionalBiz.length ? `另有 ${optionalBiz.length} 张可选扩展折叠在下方` : "全部业务报表已接入")}
        ${card("数据质量体检与同步中心", healthScoreHtml, pendingTableKeys.length ? "WorkBuddy 导入后刷新即点亮" : "全链路体检通过")}
      </div>
      <details class="tech-fold">
        <summary>实施与技术人员诊断详情（标准表契约、连接器状态、挂起回放与跨源规则）</summary>
        <div class="grid g2">
          ${card("全量标准表契约矩阵", `<div class="tw"><table><thead><tr><th>标准表 / 业务名</th><th>阶段</th><th>状态</th><th>行数</th><th class="l">影响视角</th></tr></thead><tbody>${cRows}</tbody></table></div>`)}
          ${card("预置经营场景就绪矩阵", `<div class="tw"><table><thead><tr><th>场景</th><th>状态</th><th>单据入口</th><th class="l">缺口说明</th></tr></thead><tbody>${scRows}</tbody></table></div>`)}
        </div>
        <div style="margin-top:14px">${card("技术实施建议与取数口径说明", `<ul style="padding-left:18px;font-size:12.5px;line-height:1.9">${(d.next_actions || []).map((a) => `<li>${esc(a)}</li>`).join("") || "<li>基础数据已就绪</li>"}</ul><hr style="margin:10px 0;border:0;border-top:1px dashed var(--line)"><ul style="padding-left:18px;font-size:12px;color:var(--sub);line-height:1.8">${(d.caliber_rules || []).map((r) => `<li>${esc(r)}</li>`).join("")}</ul>`)}</div>
        <div style="margin-top:14px">${card("已注册 ERP 连接器底座", `<div class="tw"><table><thead><tr><th>连接器 ID</th><th class="l">显示名称</th><th>路线/形态</th><th>产出表数</th><th>核实/令牌</th><th class="l">本机 CLI 指引</th></tr></thead><tbody>${connRows || '<tr><td colspan="6" class="l">尚未发现连接器清单</td></tr>'}</tbody></table></div>`)}</div>
        <div class="grid g2" style="margin-top:14px">
          ${card("待归属挂起样本（最多5条摘要）", `<div class="tw"><table><thead><tr><th>报表</th><th>单据</th><th>来源货号</th><th>原因</th><th>金额</th></tr></thead><tbody>${qRows || '<tr><td colspan="5" class="l">当前无待解挂样本</td></tr>'}</tbody></table></div>` + (state.boot.can_write_ontology ? `<div style="margin-top:10px"><button type="button" class="btn-primary btn-sm" id="btn-replay-q" data-pending-rows="${Number(k.quarantine_pending_rows || 0)}">尝试回放解挂</button> <span id="replay-msg" class="sub"></span></div>` : ""))}
          ${card("跨源规则发现与版本治理", '<div id="ont-discover-box" class="loading-box" style="padding:18px">正在扫描规则候选…</div>', state.boot.can_write_ontology ? "管理员可预演并确认写入" : "只读预览模式")}
        </div>
      </details>
    `;
  }

  async function mountDataOntology() {
    mountOrderPanel();
    const replayBtn = $("btn-replay-q");
    if (replayBtn) {
      replayBtn.addEventListener("click", async () => {
        const pendingCnt = Number(replayBtn.dataset.pendingRows || 0);
        const ask = `确认执行挂起单据回放解挂吗？\n当前待核挂起共 ${pendingCnt} 行，回放将尝试把已满足条件的单据写入正式账表并记录差异披露。`;
        if (typeof global.confirm === "function" && !global.confirm(ask)) return;
        try {
          const r = await API.post("/api/workbench/ontology/replay-quarantine", {});
          $("replay-msg").textContent = `已解挂 ${r.resolved_count} 条，仍待核 ${r.still_pending_count} 条` + (r.disclosures.length ? `（触发 ${r.disclosures.length} 条冻结差异披露）` : "");
          loadActiveTab();
        } catch (err) {
          $("replay-msg").textContent = err.message;
        }
      });
    }
    const box = $("ont-discover-box");
    if (!box) return;
    try {
      const disc = await API.get("/api/workbench/ontology/discover");
      const cands = disc.rule_candidates || [];
      const rules = disc.existing_rules || [];
      const candHtml = cands.length
        ? `<div class="tw"><table><thead><tr><th>关系类型</th><th>候选说明</th><th>命中数</th><th>冲突数</th><th>操作</th></tr></thead><tbody>${cands.map((c, idx) => `<tr><td>${esc(c.link_type)}</td><td class="l">${esc(c.title)}</td><td>${c.matched_count}</td><td>${c.conflict_count}</td><td><button type="button" class="btn-ghost btn-sm btn-pv-rule" data-idx="${idx}">预演样本</button></td></tr>`).join("")}</tbody></table></div>`
        : '<p class="pos">当前暂无待归纳的跨源规则候选。</p>';
      const existHtml = rules.length
        ? `<div class="tw" style="margin-top:12px"><table><thead><tr><th>规则ID</th><th>版本</th><th>状态</th><th>业务依据</th><th>操作</th></tr></thead><tbody>${rules.map((r) => `<tr><td><code>${esc(r.rule_id)}</code></td><td>v${r.rule_version}</td><td><span class="pill ${r.status === "confirmed" ? "p-g" : "p-n"}">${r.status === "confirmed" ? "已生效" : esc(r.status)}</span></td><td class="l">${esc(r.evidence_ref)}</td><td>${(r.status === "confirmed" && state.boot.can_write_ontology) ? `<button type="button" class="btn-ghost btn-sm btn-rev-rule" data-rid="${esc(r.rule_id)}" data-ver="${r.rule_version}">撤销此版本</button>` : "-"}</td></tr>`).join("")}</tbody></table></div>`
        : "";
      box.className = "";
      box.innerHTML = candHtml + existHtml;

      box.querySelectorAll(".btn-pv-rule").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const cand = cands[Number(btn.dataset.idx)];
          openDrawer("规则预演与确认", '<div class="loading-box">正在抽样预演…</div>');
          try {
            const pv = await API.post("/api/workbench/ontology/preview-rule", { rule_spec: cand.rule_spec, sample_size: 10 });
            const canConfirm = state.boot.can_write_ontology;
            openDrawer("规则预演与确认", `
              <p><b>${esc(cand.title)}</b> · 命中 <b>${pv.matched_count}</b> 条 · 冲突 <b>${pv.conflict_count}</b> 条</p>
              ${renderMaskedSamplesTable(pv.samples)}
              ${canConfirm ? `<div style="margin-top:12px"><label style="display:block;margin-bottom:6px">业务依据（必填）<input id="inp-rule-ev" style="width:100%;margin-top:4px;padding:6px" placeholder="例如：财务确认货号映射规则"></label><button type="button" class="btn-primary" id="btn-confirm-rule">确认写入规则</button> <span id="confirm-msg" class="sub"></span></div>` : '<p class="warn">仅管理员或财务角色在正式模式下可执行写入确认。</p>'}
            `);
            const cbtn = $("btn-confirm-rule");
            if (cbtn) {
              cbtn.addEventListener("click", async () => {
                const evTxt = ($("inp-rule-ev").value || "").trim();
                if (!evTxt) { $("confirm-msg").textContent = "请填写业务依据"; return; }
                try {
                  const cr = await API.post("/api/workbench/ontology/confirm-rule", { rule_id: cand.suggested_rule_id, rule_spec: cand.rule_spec, evidence: evTxt });
                  $("confirm-msg").textContent = `已确认 ${cr.rule_id} v${cr.rule_version}（${cr.confirmed_count} 条）`;
                  loadActiveTab();
                } catch (err) {
                  $("confirm-msg").textContent = err.message;
                }
              });
            }
          } catch (err) {
            openDrawer("规则预演失败", `<p class="neg">${esc(err.message)}</p>`);
          }
        });
      });

      box.querySelectorAll(".btn-rev-rule").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const rid = btn.dataset.rid;
          const ver = Number(btn.dataset.ver);
          if (typeof global.confirm === "function" && !global.confirm(`确认撤销规则 ${rid} v${ver} 吗？`)) return;
          try {
            await API.post("/api/workbench/ontology/revoke-rule", { rule_id: rid, rule_version: ver, reason: "工作台人工撤销" });
            loadActiveTab();
          } catch (err) {
            openDrawer("撤销失败", `<p class="neg">${esc(err.message)}</p>`);
          }
        });
      });
    } catch (err) {
      box.innerHTML = `<p class="neg">${esc(err.message)}</p>`;
    }
  }

  function renderMultiDocLinks(items, prefix) {
    if (!items || !items.length) return "-";
    return items.map((it) => docLinkHtml(it.doc_no || it.ref, it.detail_url, prefix || (String(it.ref || "").startsWith("sales_order:") ? "sales_order" : "evidence"))).join("、");
  }

  function renderFinance(env) {
    if (env.availability.status === "locked") return missBox("毛利与应收", env.availability);
    const d = env.data;
    const k = d.kpi || {};
    const b = d.blocks || {};
    const dimMargins = d.dimension_margins || [];
    const hasDimGp = dimMargins.some((r) => r.gross_profit_one_cents != null);
    const dimRows = dimMargins
      .map((r) =>
        hasDimGp
          ? `<tr>${clipCell(r.node_name)}<td>${fmtYuanOrPending(r.net_sales_cents)}</td><td>${r.gross_profit_one_cents != null ? C.fmtYuan(r.gross_profit_one_cents) : "—"}</td><td>${r.gross_margin_one_pct != null ? fmtPct(r.gross_margin_one_pct) : "—"}</td><td>${r.missing_cost_rows}</td><td>${C.fmtYuan(r.missing_cost_revenue_cents)}</td></tr>`
          : `<tr>${clipCell(r.node_name)}<td><b>${fmtYuanOrPending(r.net_sales_cents)}</b></td><td>${r.missing_cost_rows}</td></tr>`,
      )
      .join("");
    const metricLabel = (mn) =>
      ({
        net_sales_cents: "期间净销售额",
        gross_sales_cents: "退前毛销售",
        returns_cents: "销退金额",
        gross_profit_one_cents: "已核毛利一",
        gross_profit_two_cents: "扣费后毛利二",
      })[mn] || mn;
    const diffRows = (d.recalc_diffs || []).map((r) => `<tr><td>${esc(metricLabel(r.metric_name))}</td><td>${esc(r.period)}</td><td>${C.fmtYuan(r.old_value_cents)}</td><td>${C.fmtYuan(r.new_value_cents)}</td><td class="${r.delta_cents < 0 ? "neg" : "pos"}">${C.fmtYuan(r.delta_cents)}</td><td class="l">${renderMultiDocLinks(r.changed_docs, "evidence")}</td></tr>`).join("");
    const frozenRows = (d.frozen_snapshots || []).map((f) => `<tr><td>${esc(metricLabel(f.metric_name))}</td><td>${esc(f.period)}</td><td><b>${f.value_cents == null ? esc(f.status_note || "待核（全量缺成本）") : C.fmtYuan(f.value_cents)}</b></td><td>${esc(String(f.cutoff_at || "").slice(0, 16).replace("T", " "))}</td></tr>`).join("");
    const arRows = (d.ar_customers || []).map((a) => `<tr>${clipCell(a.customer_name)}<td>${esc(a.snapshot_date)}</td><td><b>${C.fmtYuan(a.balance_cents)}</b></td></tr>`).join("");
    const gp1Card = k.gross_profit_one_cents == null
      ? kpiBox("毛利一", "待核", pendingProfitHint(k), "", "n")
      : (k.cost_coverage_status === "partial"
        ? moneyKpiBox("毛利一（部分）", k.gross_profit_one_cents, `成本覆盖 ${k.covered_cost_rows || 0}/${k.total_cost_rows || 0} 行`, k.gross_profit_one_cents < 0 ? "neg" : "pos", k.gross_profit_one_cents < 0 ? "r" : "g", { badgeText: `毛利率 ${fmtPct1(k.gross_margin_one_pct)}`, badgeCls: k.gross_profit_one_cents < 0 ? "p-r" : "p-g" })
        : moneyKpiBox("毛利一", k.gross_profit_one_cents, `已核成本销售毛利 · 悬停看精确原值`, k.gross_profit_one_cents < 0 ? "neg" : "pos", k.gross_profit_one_cents < 0 ? "r" : "g", { badgeText: `毛利率 ${fmtPct1(k.gross_margin_one_pct)}`, badgeCls: k.gross_profit_one_cents < 0 ? "p-r" : "p-g" }));
    const gp2Card = k.gross_profit_one_cents == null && b.fee_ledger_ready
      ? kpiBox("扣费后毛利二", "待核", pendingProfitHint(k), "", "n")
      : ((b.fee_ledger_ready && k.gp2_applicable !== false)
        ? moneyKpiBox("扣费后毛利二", k.gross_profit_two_cents, `补偿 ${fmtMoneyText(k.confirmed_comp_cents)} · 垫付 ${fmtMoneyText(k.advanced_cents)}`, k.gross_profit_two_cents < 0 ? "neg" : "pos", k.gross_profit_two_cents < 0 ? "r" : "g", { badgeText: "净额毛利二", badgeCls: k.gross_profit_two_cents < 0 ? "p-r" : "p-g" })
        : kpiBox("扣费后毛利二", b.fee_ledger_ready ? "仅整月可算" : "未接入", b.fee_ledger_ready ? "切回整月全盘查看" : "待补费用与返利台账", "", "n", { badgeText: "口径受限", badgeCls: "p-n" }));
    const dimTitle = hasDimGp
      ? (d.dimension_margin_mode === "order_route" ? "区域 / 线路经营毛利" : "维度 / 线路已核毛利")
      : "区域 / 线路销售分布";
    const dimMeta = hasDimGp
      ? (d.dimension_margin_mode === "order_route" ? "来自销售单区域" : "")
      : (dimMargins.length ? "分组毛利待核" : "");
    const feeMixList = d.fee_mix || [];
    const feeMixTotal = feeMixList.reduce((acc, x) => acc + Number(x.value || 0), 0);
    const feeColors = ["#4f46e5", "#2563eb", "#0ea5e9", "#16a34a", "#f59e0b", "#8b5cf6", "#ec4899"];
    const feeBarsHtml = feeMixList
      .map((item, idx) => {
        const val = Number(item.value || 0);
        const pct = feeMixTotal > 0 ? (val / feeMixTotal) * 100 : 0;
        const col = feeColors[idx % feeColors.length];
        return `
          <div class="fee-bar-row">
            <div class="fee-bar-top">
              <span><b>${esc(item.label)}</b></span>
              <span><b>${esc(C.fmtYuan(val))}</b> <span class="sub">(${pct.toFixed(1)}%)</span></span>
            </div>
            <div class="fee-bar-track"><i style="width:${Math.max(4, pct).toFixed(1)}%;background:${col}"></i></div>
          </div>
        `;
      })
      .join("");
    const feeMixBlock = feeMixList.length
      ? `<div class="grid g2" style="margin-top:14px">${card("期间费用构成", '<div id="fn-feemix" class="ch s"></div>', `合计 ${fmtMoneyText(feeMixTotal)}`)}${card("费用项目金额与占比明细", `<div class="fee-bar-list">${feeBarsHtml}</div>`, `共 ${feeMixList.length} 项费用`)}</div>`
      : (d.fee_mix_scope_note
        ? `<div style="margin-top:14px">${card("期间费用构成", `<p class="sub" style="padding:10px 4px">${esc(d.fee_mix_scope_note)}</p>`, "整月全盘口径")}</div>`
        : "");

    const wcCard = k.working_capital_cents != null
      ? moneyKpiBox(
          "经营资金占用",
          k.working_capital_cents,
          k.working_capital_basis === "full_four_component"
            ? `应付 ${fmtMoneyText(k.payable_total_cents)} · 预付 ${fmtMoneyText(k.prepayment_total_cents)}`
            : "往来净额口径（毛额待核）",
          "",
          k.ap_overdue_cents > 0 ? "r" : "b",
          {
            badgeText: k.ap_overdue_cents > 0 ? "含逾期应付" : "库存+应收+预付−应付",
            badgeCls: k.ap_overdue_cents > 0 ? "p-r" : "p-g",
          },
        )
      : kpiBox(
          "经营资金占用",
          "待核",
          k.known_inv_plus_ar_subtotal_cents != null
            ? `库存已核+应收 ${fmtMoneyText(k.known_inv_plus_ar_subtotal_cents)}（缺应付或未核库存）`
            : "补齐库存快照成本、应收与应付后核算",
          "warn",
          "o",
          { badgeText: "待核", badgeCls: "p-o" },
        );

    return `
      ${env.availability.status === "partial" ? missBox("部分财务报表", env.availability) : ""}
      ${sec("01", "核心财务损益与资金占用", "金额按万规整 · 悬停查看精确到分原值")}
      <div class="grid ${kpiGridClass(5)}">
        ${moneyKpiBox("净销售额", k.net_sales_cents, `退前 ${fmtMoneyText(k.gross_sales_cents)} · 退货 ${fmtMoneyText(k.returns_cents)}`, "", "b", { badgeText: "净销口径", badgeCls: "p-b" })}
        ${gp1Card}
        ${gp2Card}
        ${b.ar_ready ? arKpiBox(k, b.payments_ready ? ` · 收款 ${fmtMoneyText(k.payment_total_cents)}` : "") : kpiBox("应收余额", "未接入", "待补客户应收表", "", "n", { badgeText: "未接入", badgeCls: "p-n" })}
        ${wcCard}
      </div>
      ${sec("02", "应收账龄分档、应付到期节奏与经营资金占用", "只做真实归属 · 四分量守恒对齐")}
      <div id="fn-working-capital-slot"></div>
      ${sec("03", "损益瀑布桥与区域分布")}
      <div class="grid g2">
        ${card("损益瀑布桥（毛销售 → 毛利一 → 毛利二）", '<div id="fn-waterfall" class="ch"></div>', "")}
        ${card(dimTitle, `<div class="tw"><table><thead><tr>${hasDimGp ? "<th>区域 / 维度</th><th>净销售额</th><th>毛利一</th><th>毛利率</th><th>缺成本行</th><th>缺成本收入</th>" : "<th>区域 / 维度</th><th>净销售额</th><th>销售行数</th>"}</tr></thead><tbody>${dimRows || `<tr><td colspan="${hasDimGp ? 6 : 3}" class="l">暂无区域数据</td></tr>`}</tbody></table></div>`, dimMeta)}
      </div>
      ${feeMixBlock}
      ${sec("04", "冻结对账差异与客户应收")}
      <div class="grid g2">
        ${card("月结冻结快照与跨月反过账差异", `<div class="tw"><table class="tbl-compact"><thead><tr><th>指标</th><th>期间</th><th>原冻结</th><th>重算值</th><th>差异</th><th class="l">变动原单</th></tr></thead><tbody>${diffRows || '<tr><td colspan="6" class="l">暂无跨月反过账差异</td></tr>'}</tbody></table></div>` + (frozenRows ? `<div class="tw" style="margin-top:10px"><table class="tbl-compact"><thead><tr><th>已冻结指标</th><th>期间</th><th>冻结值</th><th>截数时点</th></tr></thead><tbody>${frozenRows}</tbody></table></div>` : ""))}
        ${b.ar_ready ? card("客户应收余额排行", `<div class="tw"><table><thead><tr><th>客户</th><th>快照日</th><th>应收余额</th></tr></thead><tbody>${arRows || '<tr><td colspan="3" class="l">暂无应收明细</td></tr>'}</tbody></table></div>`) : missBox("客户应收账款", { missing_tables: ["std_ar_snapshots"], missing_dimensions: [], unlock_hint: "导入客户应收余额表后展示客户欠款排行" })}
      </div>
    `;
  }

  function mountFinanceCharts(env) {
    if (env.availability.status === "locked") return;
    if (global.SMBWorkingCapital && $("fn-working-capital-slot")) {
      global.SMBWorkingCapital.mount($("fn-working-capital-slot"), env.data.working_capital_report, C.fmtYuan);
    }
    const wfRows = (env.data.waterfall || []).map((s) => ({
      ...s,
      displayLabel: BIZ_WF_LABELS[s.label] || s.label,
    }));
    C.waterfall($("fn-waterfall"), { rows: wfRows, height: 295 });
    if ($("fn-feemix")) {
      C.donut($("fn-feemix"), { rows: env.data.fee_mix || [], formatValue: C.fmtYuan, centerTitle: "费用合计", height: 260 });
    }
  }

  function buildProcStockRowsHtml(stockList, hasExpiry, statusFilter, whFilter) {
    let filtered = stockList || [];
    if (statusFilter && statusFilter !== "all") {
      filtered = filtered.filter((it) => {
        if (statusFilter === "near_expiry") {
          return it.stock_status === "near_expiry" || String(it.expiry_status || "").includes("临期");
        }
        return String(it.stock_status || "") === statusFilter;
      });
    }
    if (whFilter && whFilter !== "all") {
      filtered = filtered.filter((it) => String(it.warehouse_name || "") === whFilter);
    }
    if (!filtered.length) {
      return `<tr><td colspan="${hasExpiry ? 7 : 6}" class="l">当前筛选下暂无匹配库存项</td></tr>`;
    }
    return filtered.map((it) => {
      const label = STOCK_STATUS_LABELS[it.stock_status] || it.stock_status;
      const expRaw = String(it.expiry_status || "");
      const expCell = !expRaw || expRaw.includes("缺效期依据")
        ? `<td class="l" style="color:var(--muted)">—</td>`
        : `<td class="l"><span class="pill ${expRaw.includes("过期") || expRaw.includes("-") ? "p-r" : expRaw.includes("临期") ? "p-o" : "p-g"}">${esc(expRaw)}</span></td>`;
      return `<tr>${clipCell(it.warehouse_name, "cell-clip-sm")}${skuCellHtml(it.sku, it.product_name)}<td>${it.available != null ? esc(it.available) : "—"}</td><td>${it.daily_avg_base_qty != null ? esc(it.daily_avg_base_qty) : "—"}</td><td title="${it.days_of_supply == null ? "近30天无销量" : ""}">${it.days_of_supply != null ? it.days_of_supply + " 天" : "—"}</td><td><span class="pill ${it.stock_status === "stockout_risk" ? "p-r" : it.stock_status === "overstock_risk" ? "p-o" : "p-g"}">${esc(label)}</span></td>${hasExpiry ? expCell : ""}</tr>`;
    }).join("");
  }

  function renderProcurement(env) {
    if (env.availability.status === "locked") return missBox("库存与采购", env.availability);
    const d = env.data;
    const k = d.kpi || {};
    const b = d.blocks || {};
    const costVisible = canSeeProcurementCost() && Boolean(k.cost_visible);
    const hasFilterScope = Boolean(state.filters.warehouse || state.filters.sku);
    const scopeTag = hasFilterScope ? "（已按筛选同步）" : "";
    const stockList = d.stock_items || [];
    const hasExpiry = stockList.some((it) => it.expiry_status && !String(it.expiry_status).includes("缺效期依据"));
    const stockRows = buildProcStockRowsHtml(stockList, hasExpiry, state.procStatusFilter, state.procWhFilter);
    const poRows = (d.purchase_orders || []).map((p) => `<tr><td>${docLinkHtml(p.doc_no, p.detail_url, "evidence")}</td><td>${esc(p.business_date)}</td>${clipCell(p.supplier_name)}<td>${p.line_count}</td><td>${p.total_base_qty}</td>${costVisible ? `<td>${C.fmtYuan(p.amount_cents)}</td><td>${C.fmtYuan(p.min_unit_price_cents)}~${C.fmtYuan(p.max_unit_price_cents)}</td>` : ""}</tr>`).join("");

    const stockTotalCnt = Number(d.stock_items_total_count || stockList.length);
    const expiryTag = hasExpiry ? "" : " · 未接批次效期";
    const stockMeta = stockTotalCnt > stockList.length
      ? `前 ${stockList.length} / 共 ${stockTotalCnt} 项正常可售${expiryTag}`
      : `共 ${stockTotalCnt} 项正常可售${expiryTag}`;
    const useQtyChart = Boolean(k.stock_chart_uses_qty || !costVisible || k.inventory_value_cents == null);
    const dead = d.expired_dead_stock || { lot_count: 0, sku_count: 0, total_qty: 0, items: [] };
    const deadLots = Number(dead.lot_count || 0);
    const deadItems = Array.isArray(dead.items) ? dead.items : [];
    const hasSellableVal = costVisible && k.sellable_inventory_value_cents != null;
    const invValCents = hasSellableVal ? k.sellable_inventory_value_cents : k.inventory_value_cents;
    const invValTitle = deadLots > 0 && k.expired_dead_stock_value_cents != null ? "有效可售库存货值" : "最新库存估值";
    const invValSubParts = [];
    if (deadLots > 0 && k.expired_dead_stock_value_cents != null && k.inventory_value_cents != null) {
      invValSubParts.push(`账面总值 ${fmtMoneyText(k.inventory_value_cents)}，已剔除过期死货 ${fmtMoneyText(k.expired_dead_stock_value_cents)}`);
    } else if (k.inventory_value_cents != null) {
      invValSubParts.push(k.missing_cost_skus ? `另有 ${k.missing_cost_skus} 品缺进价` : "成本齐全 · 悬停看精确原值");
    } else {
      invValSubParts.push("待补商品进价");
    }
    const deadRows = deadItems.map((it) => {
      const valTd = costVisible
        ? `<td class="neg" style="font-weight:600">${it.expired_value_cents != null ? C.fmtYuan(it.expired_value_cents) : "待核"}</td>`
        : "";
      return `<tr>${clipCell(it.warehouse_name, "cell-clip-sm")}${skuCellHtml(it.sku, it.product_name)}<td>${esc(it.production_date || "—")}</td><td>${esc(it.expiry_date || "—")}</td><td><span class="pill p-r">已过期 ${esc(it.days_expired)} 天</span></td><td>${esc(it.expired_qty)}</td>${valTd}</tr>`;
    }).join("");
    const deadCardHtml = deadLots > 0
      ? `
        <div style="margin-top:14px">
          ${card(
            "⚠️ 账面已过期未核销死货清单（已自动隔离，不污染可售库存）",
            `<div class="dead-alert-box">以下 <b>${deadLots}</b> 个批次（涉及 <b>${dead.sku_count || 0}</b> 个商品，合计 <b>${dead.total_qty || 0}</b> 件${costVisible && dead.total_value_cents != null ? `，账面估值 <b>${C.fmtYuan(dead.total_value_cents)}</b>` : ""}）已超过真实保质期但仍在 ERP 账面上未做报损核销。系统已将其自动剥离，避免影响正常在售库存的效期判断与周转测算。</div>
            <details${deadLots <= 15 ? " open" : ""}>
              <summary style="cursor:pointer;font-size:13px;font-weight:600;color:var(--brand2);margin-bottom:8px">展开 / 收起待核销过期死货明细（共 ${deadLots} 批${dead.truncated ? "，展示前 100 批" : ""}）</summary>
              <div class="tw"><table class="sticky-col"><thead><tr><th>仓库</th><th class="l">商品名称</th><th>生产日期</th><th>到期日期</th><th>过期天数</th><th>过期数量</th>${costVisible ? "<th>待核销账面额</th>" : ""}</tr></thead><tbody>${deadRows}</tbody></table></div>
            </details>`,
            `${deadLots} 批待报损核销`
          )}
        </div>
      `
      : "";

    // 卡片即筛选：库存风险状态 + 分仓一键筛选明细表
    const whNames = [];
    stockList.forEach((it) => {
      if (it.warehouse_name && !whNames.includes(it.warehouse_name)) whNames.push(it.warehouse_name);
    });
    const procCafHtml = b.stock_ready && stockList.length
      ? `<div class="caf-strip" id="proc-caf-strip">
          <button type="button" class="caf-card${state.procStatusFilter === "all" && state.procWhFilter === "all" ? " on" : ""}" data-proc-st="all"><span class="caf-k">全部可售仓品</span><span class="caf-v">${stockList.length} 项</span><span class="caf-s">点击重置筛选</span></button>
          <button type="button" class="caf-card c-red${state.procStatusFilter === "stockout_risk" ? " on" : ""}" data-proc-st="stockout_risk"><span class="caf-k">缺货风险</span><span class="caf-v">${k.stockout_risk || 0} 项</span><span class="caf-s">优先安排补采</span></button>
          <button type="button" class="caf-card c-org${state.procStatusFilter === "near_expiry" ? " on" : ""}" data-proc-st="near_expiry"><span class="caf-k">临期预警</span><span class="caf-v">${k.near_expiry || 0} 项</span><span class="caf-s">启动搭赠清库</span></button>
          <button type="button" class="caf-card c-yel${state.procStatusFilter === "overstock_risk" ? " on" : ""}" data-proc-st="overstock_risk"><span class="caf-k">积压风险</span><span class="caf-v">${k.overstock_risk || 0} 项</span><span class="caf-s">控制进货节奏</span></button>
          <button type="button" class="caf-card c-grn${state.procStatusFilter === "healthy" ? " on" : ""}" data-proc-st="healthy"><span class="caf-k">库存健康</span><span class="caf-v">${k.healthy || 0} 项</span><span class="caf-s">周转正常</span></button>
          ${whNames.slice(0, 4).map((wh) => {
            const cnt = stockList.filter((x) => x.warehouse_name === wh).length;
            return `<button type="button" class="caf-card c-pur${state.procWhFilter === wh ? " on" : ""}" data-proc-wh="${esc(wh)}"><span class="caf-k">${esc(wh)}</span><span class="caf-v">${cnt} 项</span><span class="caf-s">按仓库筛选</span></button>`;
          }).join("")}
        </div>`
      : "";

    return `
      ${sec("01", `库存风险与采购概览${scopeTag}`, "点击状态或仓库小卡立即筛选库存周转明细")}
      <div class="grid g4">
        ${b.stock_ready && k.stockout_risk != null
          ? kpiBox("缺货 / 积压 / 临期", `${k.stockout_risk} / ${k.overstock_risk} / ${k.near_expiry}`, `健康 ${k.healthy} 项` + (deadLots > 0 ? ` · 已隔离过期死货 ${deadLots} 批` : "") + (k.pending_available > 0 ? ` · 可售待核 ${k.pending_available}` : ""), "", k.stockout_risk > 0 ? "r" : "g", { badgeText: deadLots > 0 ? `死货 ${deadLots} 批` : "效期监控", badgeCls: deadLots > 0 || k.near_expiry > 0 ? "p-r" : "p-g" })
          : kpiBox("库存预警", "未接入", "待补仓库库存快照", "", "n", { badgeText: "未接入", badgeCls: "p-n" })}
        ${costVisible ? (invValCents != null ? moneyKpiBox(invValTitle, invValCents, invValSubParts.join(" · "), "", "b", { badgeText: "货值监控", badgeCls: "p-b" }) : kpiBox(invValTitle, "未接入", invValSubParts.join(" · "), "", "n")) : kpiBox("库存估值", "已脱敏", "当前岗位不展示进价", "", "n")}
        ${kpiBox("采购订单 / 供应商", `${k.po_count}`, `供应商 ${k.supplier_count} 家`, "", "b", { rawValHtml: `${esc(k.po_count)}<span class="unit">单</span>`, badgeText: `${k.supplier_count} 家供应商`, badgeCls: "p-p" })}
        ${costVisible && b.po_ready ? moneyKpiBox("期间采购金额", k.total_po_amount_cents, "按采购订单汇总 · 悬停看精确原值", "", "b", { badgeText: "采买总额", badgeCls: "p-b" }) : kpiBox("采购金额", b.po_ready ? "已脱敏" : "未接入", b.po_ready ? "当前岗位不展示进价" : "待补采购订单", "", "n")}
      </div>
      ${sec("02", "分仓结构与可售天数诊断")}
      <div class="grid g2">
        ${card("仓库可用库存分布", '<div id="pr-wh" class="ch s"></div>')}
        ${card("重点商品库存与可售天数", '<div id="pr-dos" class="ch s"></div>', useQtyChart ? "柱=可售数量 · 线=可售天数" : "柱=库存估值 · 线=可售天数")}
      </div>
      ${sec("03", "仓 × 品库存明细与采购追踪")}
      ${deadCardHtml}
      ${procCafHtml}
      <div style="margin-top:10px">${b.stock_ready ? card("仓 × 品正常可售库存周转明细", `<div class="tw"><table class="sticky-col"><thead><tr><th>仓库</th><th class="l">商品名称</th><th>可售量</th><th>日均销</th><th>可售天数</th><th>状态</th>${hasExpiry ? '<th class="l">效期判断</th>' : ""}</tr></thead><tbody id="proc-stock-tbody">${stockRows}</tbody></table></div>`, stockMeta) : missBox("仓库库存快照", { missing_tables: ["std_inventory_snapshots"], missing_dimensions: [], unlock_hint: "导入库存查询表解锁周转分析" })}</div>
      <div style="margin-top:14px">${b.po_ready ? card("采购订单与供应商明细", `<div class="tw"><table><thead><tr><th>采购单号</th><th>业务日期</th><th>供应商</th><th>明细行</th><th>基础数量</th>${costVisible ? "<th>订单金额</th><th>进价区间</th>" : ""}</tr></thead><tbody>${poRows || '<tr><td colspan="7" class="l">期间暂无采购单</td></tr>'}</tbody></table></div>`) : missBox("采购订单", { missing_tables: ["std_purchase_orders"], missing_dimensions: [], unlock_hint: "导入采购订单解锁进价追踪" })}</div>
    `;
  }

  function mountProcurementCharts(env) {
    if (env.availability.status === "locked") return;
    C.donut($("pr-wh"), { rows: env.data.warehouse_distribution || [], centerTitle: "总可用量", height: 280 });
    const k = env.data.kpi || {};
    const costVisible = canSeeProcurementCost() && Boolean(k.cost_visible);
    const useQty = Boolean(k.stock_chart_uses_qty || !costVisible || k.inventory_value_cents == null);
    const rawDos = env.data.sku_chart || [];
    const topDos = rawDos.length > 12
      ? [...rawDos].sort((a, b) => Number(b.barValue || 0) - Number(a.barValue || 0)).slice(0, 12)
      : rawDos;
    const dosRows = topDos.map((r) => {
      const disp = String(r.display_label || r.label || "").trim();
      return {
        ...r,
        label: disp,
        fullLabel: disp,
        subtitle: r.display_label && r.display_label !== r.label ? `商品条码：${r.label}` : "",
      };
    });
    C.barLine($("pr-dos"), {
      rows: dosRows,
      barName: useQty ? "可售数量" : "库存估值",
      lineName: "可售天数(天)",
      lineUnit: "天",
      formatBar: useQty ? (v) => String(v) : C.fmtYuan,
      height: 280,
    });

    const stockList = env.data.stock_items || [];
    const hasExpiry = stockList.some((it) => it.expiry_status && !String(it.expiry_status).includes("缺效期依据"));
    const refreshProcRows = () => {
      const tbody = $("proc-stock-tbody");
      if (tbody) {
        tbody.innerHTML = buildProcStockRowsHtml(stockList, hasExpiry, state.procStatusFilter, state.procWhFilter);
      }
      const strip = $("proc-caf-strip");
      if (strip && typeof strip.querySelectorAll === "function") {
        strip.querySelectorAll("button[data-proc-st]").forEach((b) => {
          const isAll = b.dataset.procSt === "all";
          const on = isAll
            ? state.procStatusFilter === "all" && state.procWhFilter === "all"
            : state.procStatusFilter === b.dataset.procSt;
          if (b.classList) b.classList.toggle("on", on);
        });
        strip.querySelectorAll("button[data-proc-wh]").forEach((b) => {
          if (b.classList) b.classList.toggle("on", state.procWhFilter === b.dataset.procWh);
        });
      }
    };
    const strip = $("proc-caf-strip");
    if (strip && typeof strip.querySelectorAll === "function") {
      strip.querySelectorAll("button[data-proc-st]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const v = btn.dataset.procSt || "all";
          state.procStatusFilter = v;
          if (v === "all") state.procWhFilter = "all";
          refreshProcRows();
        });
      });
      strip.querySelectorAll("button[data-proc-wh]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const v = btn.dataset.procWh || "all";
          state.procWhFilter = state.procWhFilter === v ? "all" : v;
          refreshProcRows();
        });
      });
    }
  }

  function renderFulfillment(env) {
    if (env.availability.status === "locked") return missBox("仓配与盘点", env.availability);
    const d = env.data;
    const k = d.kpi || {};
    const b = d.blocks || {};
    const flRows = (d.fulfillment_links || []).map((r) => {
      const srcLbl = BIZ_MOVE_KIND_LABELS[r.source_kind] || r.source_kind;
      const carLbl = BIZ_CARRIER_LABELS[r.carrier_used] || r.carrier_used;
      const keyDisp = r.effective_order_line_key ? "已匹配原订单行" : "未关联订单";
      return `<tr><td>${esc(srcLbl)}</td><td>${docLinkHtml(r.source_doc_no, r.detail_url, "evidence")}</td><td>${esc(r.business_date)}</td>${skuCellHtml(r.sku, r.product_name)}<td>${r.base_qty}</td><td><span class="pill ${r.carrier_used === "conflict" ? "p-r" : r.carrier_used === "unlinked" ? "p-o" : "p-g"}">${esc(carLbl)}</span></td><td class="l" title="${esc(r.effective_order_line_key || "")}">${esc(keyDisp)}</td></tr>`;
    }).join("");
    const cdRows = (d.count_differences || []).map((c) => `<tr><td>${docLinkHtml(c.doc_no, c.detail_url, "evidence")}</td><td>${esc(c.business_date)}</td><td>${esc(c.warehouse_name)}</td>${skuCellHtml(c.sku, c.product_name, "cell-clip-sm")}<td>${c.expected != null ? c.expected : "待核"}</td><td>${c.counted_qty}</td><td class="${c.difference < 0 ? "neg" : c.difference > 0 ? "pos" : ""}">${c.difference != null ? (c.difference > 0 ? `+${c.difference}` : c.difference) : "待核"}</td></tr>`).join("");
    const mvRows = (d.inventory_moves || []).map((m) => {
      const kindLbl = m.move_kind === "adjust"
        ? (m.to_warehouse ? "盘盈入仓" : "盘亏出仓")
        : (BIZ_MOVE_KIND_LABELS[m.move_kind] || m.move_kind);
      const pillCls = m.move_kind === "adjust" ? (m.to_warehouse ? "p-g" : "p-r") : "p-n";
      return `<tr><td>${docLinkHtml(m.doc_no, m.detail_url, "evidence")}</td><td>${esc(m.business_date)}</td><td><span class="pill ${pillCls}">${esc(kindLbl)}</span></td>${skuCellHtml(m.sku, m.product_name)}<td>${esc(m.from_warehouse || "—")}</td><td>${esc(m.to_warehouse || "—")}</td><td>${m.base_qty}</td><td>${esc(m.source_doc_no)}</td></tr>`;
    }).join("");

    const movesTotal = k.inventory_moves_count != null ? k.inventory_moves_count : (d.inventory_moves || []).length;
    const movesSub = (k.adjust_gain_count || k.adjust_loss_count)
      ? `盘盈 ${k.adjust_gain_count || 0} 笔 · 盘亏 ${k.adjust_loss_count || 0} 笔`
      : "库存调整与出入库明细";

    if (!b.deliveries_ready) {
      const movesMeta = movesTotal > (d.inventory_moves || []).length
        ? `共 ${movesTotal} 笔，当前展示前 ${(d.inventory_moves || []).length} 笔`
        : `共 ${movesTotal} 笔`;
      const countsCard = b.counts_ready
        ? card("单仓盘点与应存差异", `<div class="tw"><table><thead><tr><th>盘点单</th><th>日期</th><th>仓库</th><th>商品</th><th>应存</th><th>实盘</th><th>差异</th></tr></thead><tbody>${cdRows || '<tr><td colspan="7" class="l">暂无盘点单</td></tr>'}</tbody></table></div>`)
        : "";
      const movesCard = b.moves_ready
        ? card("库存盈亏与移动流水", `<div class="tw"><table class="sticky-col"><thead><tr><th>流水单</th><th>日期</th><th>类型</th><th>商品名称</th><th>出仓</th><th>入仓</th><th>基础量</th><th>来源单</th></tr></thead><tbody>${mvRows || '<tr><td colspan="8" class="l">暂无库存移动流水</td></tr>'}</tbody></table></div>`, movesMeta)
        : "";
      const bottomGrid = countsCard && movesCard
        ? `<div class="grid g2" style="margin-top:14px">${countsCard}${movesCard}</div>`
        : `<div style="margin-top:14px">${movesCard || countsCard}</div>`;
      return `
        ${sec("01", "仓配退货与库存盈亏概览")}
        <div class="grid g3">
          ${kpiBox("期间订货基础量", k.ordered_base_qty != null ? `${k.ordered_base_qty}` : "—", "来自期间销售订单汇总", "", "b")}
          ${kpiBox("库存盈亏与移动流水", `${movesTotal} 笔`, movesSub, "", "o")}
          ${kpiBox("盘点差异 / 单据冲突", `${k.count_diff_items} / ${k.carrier_conflict_count}`, "同一履约环节防重复计数", "", k.carrier_conflict_count > 0 ? "r" : "g")}
        </div>
        <div style="margin-top:14px">${card("退货率排行（按区域 / 客户）", '<div id="fl-retrank" class="ch s"></div>', "按销退 ÷ 毛销售额计算")}</div>
        ${bottomGrid}
        <p class="sub" style="margin-top:12px">注：当前已接入商品级库存盈亏调整流水与销售退货核对；ERP 暂未导出商品级出库签收明细，订/发/签对照模块暂未展开。</p>
      `;
    }

    const uncovRows = (d.uncovered_orders || []).map((u) => `<tr><td>${docLinkHtml(u.doc_no, u.detail_url, "sales_order")}</td><td>${esc(u.business_date)}</td>${clipCell(u.customer_name)}<td>${u.ordered_base_qty}</td><td><span class="pill p-o">缺出库交接</span></td></tr>`).join("");
    const olRows = (d.order_line_fulfillment || []).map((ol) => `<tr><td>${docLinkHtml(ol.doc_no, ol.detail_url, "sales_order")}</td><td>${esc(ol.business_date)}</td>${skuCellHtml(ol.sku, ol.product_name)}<td>${ol.ordered_base_qty}</td><td>${ol.evidenced_shipped_base_qty}</td><td>${ol.signed_base_qty != null ? ol.signed_base_qty : "待核"}</td><td>${ol.shortage_base_qty != null ? ol.shortage_base_qty : "待核"}</td><td><span class="pill ${ol.delivery_covered ? "p-g" : "p-o"}">${ol.delivery_covered ? "已覆盖" : "缺交接"}</span></td></tr>`).join("");
    const shippedSub = k.deliveries_missing_warehouse_count > 0
      ? `订发达成 ${fmtPct(k.fulfill_rate_pct)} · 含 ${k.deliveries_missing_warehouse_count} 单未知仓库交接`
      : `订发达成 ${fmtPct(k.fulfill_rate_pct)}`;
    const uncovSuffix = k.deliveries_missing_warehouse_count > 0 ? ` · 含${k.deliveries_missing_warehouse_count}单未知仓` : "";
    const shippedCard = k.shipped_base_qty != null
      ? kpiBox("实发基础量", `${k.shipped_base_qty}`, shippedSub, "", "b")
      : (k.evidenced_shipped_base_qty != null
        ? kpiBox("全量实发", "待核", `交接已证实发 ${k.evidenced_shipped_base_qty}${uncovSuffix} · 缺 ${k.uncovered_order_count || 0} 单交接 · 达成待核`, "warn", "o")
        : kpiBox("实发基础量", "待核", "缺出库凭据", "", "n"));
    const signedSub = k.shortage_base_qty != null ? `发后短缺 ${k.shortage_base_qty}` : "任一缺签收即标待核";
    const netSub = k.net_shipped_base_qty != null
      ? "实发 − 实证回仓"
      : (k.unverified_return_lines > 0 ? `售后冲减 ${k.after_sales_return_base_qty}（缺回仓凭据）` : "全量实发待核");

    return `
      ${env.availability.status === "partial" ? missBox("部分仓配报表尚未接入", env.availability) : ""}
      ${sec("01", "订 / 发 / 签 / 净发履约概览")}
      <div class="grid g5">
        ${kpiBox("订货基础量", k.ordered_base_qty != null ? `${k.ordered_base_qty}` : "待核", k.total_order_lines ? `已证交接行 ${k.covered_order_lines || 0}/${k.total_order_lines}` : (k.ordered_base_qty == null ? "缺期间销售订单行" : ""), "", "b")}
        ${shippedCard}
        ${kpiBox("签收基础量", k.signed_base_qty != null ? `${k.signed_base_qty}` : "待核", signedSub, "", "g")}
        ${kpiBox("净发货基础量", k.net_shipped_base_qty != null ? `${k.net_shipped_base_qty}` : "待核", netSub, "", "b")}
        ${kpiBox("盘点差异 / 单据冲突", `${k.count_diff_items} / ${k.carrier_conflict_count}`, "同一履约环节防重复计数", "", k.carrier_conflict_count > 0 ? "r" : "y")}
      </div>
      ${uncovRows ? `<div style="margin-top:14px">${card("缺出库交接凭据的订单", `<div class="tw"><table><thead><tr><th>原单号</th><th>业务日期</th><th>客户</th><th>订货量</th><th>状态</th></tr></thead><tbody>${uncovRows}</tbody></table></div>`)}</div>` : ""}
      <div class="grid g2" style="margin-top:14px">
        ${card("订 / 发 / 签 / 净发四段对照", '<div id="fl-funnel" class="ch s"></div>', "按订单、出库、签收、净发四阶段核对")}
        ${card("退货率排行（按区域 / 客户）", '<div id="fl-retrank" class="ch s"></div>', "按销退 ÷ 毛销售额计算")}
      </div>
      <div style="margin-top:14px">${card("按原单商品行履约对照（订 / 发 / 签 / 短缺）", `<div class="tw"><table class="sticky-col"><thead><tr><th>原单号</th><th>日期</th><th>商品名称</th><th>订货量</th><th>已证实发</th><th>签收量</th><th>发后短缺</th><th>交接状态</th></tr></thead><tbody>${olRows || '<tr><td colspan="8" class="l">暂无期间订单行</td></tr>'}</tbody></table></div>`)}</div>
      <div style="margin-top:14px">${card("出库与退货履约链路明细", `<div class="tw"><table class="sticky-col"><thead><tr><th>类型</th><th>单号</th><th>日期</th><th>商品名称</th><th>基础量</th><th>关联状态</th><th class="l">订单匹配</th></tr></thead><tbody>${flRows || '<tr><td colspan="7" class="l">暂无出库/退货履约流水</td></tr>'}</tbody></table></div>`)}</div>
      <div style="margin-top:14px">${b.counts_ready ? card("单仓盘点与应存差异", `<div class="tw"><table class="sticky-col"><thead><tr><th>盘点单</th><th>日期</th><th>仓库</th><th>商品</th><th>应存</th><th>实盘</th><th>差异</th></tr></thead><tbody>${cdRows || '<tr><td colspan="7" class="l">暂无盘点单</td></tr>'}</tbody></table></div>`) : missBox("仓库盘点单", { missing_tables: ["std_stock_counts"], missing_dimensions: [], unlock_hint: "导入盘点单解锁应存差异核对" })}</div>
      <div style="margin-top:14px">${b.moves_ready ? card("库存出入库移动流水", `<div class="tw"><table class="sticky-col"><thead><tr><th>流水单</th><th>日期</th><th>类型</th><th>商品名称</th><th>出仓</th><th>入仓</th><th>基础量</th><th>来源单</th></tr></thead><tbody>${mvRows || '<tr><td colspan="8" class="l">暂无库存移动流水</td></tr>'}</tbody></table></div>`) : missBox("库存出入库流水", { missing_tables: ["std_inventory_moves"], missing_dimensions: [], unlock_hint: "导入库存移动表解锁出入库追溯" })}</div>
    `;
  }

  function mountFulfillmentCharts(env) {
    if (env.availability.status === "locked") return;
    if ($("fl-funnel")) C.funnelCompare($("fl-funnel"), { rows: env.data.funnel || [] });
    C.hbar($("fl-retrank"), {
      rows: (env.data.return_rate_ranking || []).slice(0, 15).map((r) => ({ label: r.name, value: r.return_rate_pct })),
      formatValue: (v, r) => (r.pending || v == null ? "待核" : `${Number(v).toFixed(2)}%`),
      emptyText: "暂无线路或客户销售退货记录",
      maxBars: 15,
    });
  }

  function renderExpensesRoi(env) {
    if (env.availability.status === "locked") return missBox("费用与返利", env.availability);
    const d = env.data;
    const k = d.kpi || {};
    const skuRows = (d.sku_roi || []).map((r) => `<tr>${skuCellHtml(r.sku, r.product_name)}<td>${r.line_count}</td><td>${r.net_sales_cents != null ? C.fmtYuan(r.net_sales_cents) : "不适用"}</td><td>${C.fmtYuan(r.fee_cents)}</td><td>${fmtPct(r.fee_rate_pct)}</td></tr>`).join("");
    const unallocRows = (d.unallocated_fees || []).map((u) => `<tr><td>${docLinkHtml(u.doc_no, u.detail_url, "evidence")}${u.line_no ? `<span class="sub" style="margin-left:4px">#${esc(u.line_no)}</span>` : ""}</td><td>${esc(u.business_date)}</td><td>${esc(u.charge_type)}</td><td>${C.fmtYuan(u.amount_cents)}</td></tr>`).join("");
    const ldRows = (d.ledger_entries || []).map((l) => {
      const evLbl = BIZ_EVIDENCE_LABELS[l.evidence_status] || l.evidence_status;
      return `<tr><td>${esc(l.period)}</td>${clipCell(l.counterparty, "cell-clip-sm")}${clipCell(l.item_name, "cell-clip-sm")}<td>${C.fmtYuan(l.receivable_cents)}</td><td>${C.fmtYuan(l.received_cents)}</td><td>${C.fmtYuan(l.confirmed_comp_cents)}</td><td>${C.fmtYuan(l.advanced_cents)}</td><td>${C.fmtYuan(l.cost_offset_cents)}</td><td><span class="pill ${l.evidence_status === "complete" ? "p-g" : "p-o"}">${esc(evLbl)}</span></td></tr>`;
    }).join("");
    const stRows = (d.settlements || []).map((s) => `<tr><td>${docLinkHtml(s.doc_no, s.detail_url, "evidence")}</td>${clipCell(s.counterparty, "cell-clip-sm")}<td>${C.fmtYuan(s.settled_cents)}</td><td>${C.fmtYuan(s.fees_cents)}</td><td>${s.bank_cents != null ? C.fmtYuan(s.bank_cents) : '<span class="pill p-o">到账待核</span>'}</td><td class="l">${renderMultiDocLinks(s.sources, "evidence")}</td><td class="l">${renderMultiDocLinks(s.fee_docs, "evidence")}</td><td class="l">${renderMultiDocLinks(s.bank_docs, "evidence")}</td></tr>`).join("");

    const b = d.blocks || {};
    if (b.fees_ready && !b.ledger_ready && !b.settlements_ready) {
      const feeRateSub = k.fee_rate_applicable === false
        ? "局部筛选下不计算全盘费销比"
        : `占净销售 ${fmtPct(k.fee_rate_pct)}`;
      const bankCard = b.receipts_ready
        ? kpiBox("银行账户入账回单", k.bank_receipts_total_cents != null ? C.fmtYuan(k.bank_receipts_total_cents) : "—", `期间银行入账 ${k.bank_receipts_count || 0} 笔`, "", "g")
        : "";
      const kpiGridCls = b.receipts_ready ? "grid g4" : "grid g3";
      const rightCard = skuRows
        ? card("分商品费用投产表", `<div class="tw"><table class="sticky-col"><thead><tr><th>商品名称</th><th>费用行数</th><th>净销售额</th><th>归属费用额</th><th>费销比</th></tr></thead><tbody>${skuRows}</tbody></table></div>`, d.sku_roi_scope_note || "")
        : card("未分配到商品的公司级费用（单列）", `<div class="tw"><table class="tbl-compact"><thead><tr><th>费用单</th><th>日期</th><th>费用类型</th><th>金额</th></tr></thead><tbody>${unallocRows || '<tr><td colspan="4" class="l">暂无期间公司级费用</td></tr>'}</tbody></table></div>`, "按原表如实单列，不强行均摊");
      const extraUnalloc = skuRows
        ? `<div style="margin-top:14px">${card("未分配到商品的公司级费用（单列）", `<div class="tw"><table class="tbl-compact"><thead><tr><th>费用单</th><th>日期</th><th>费用类型</th><th>金额</th></tr></thead><tbody>${unallocRows || '<tr><td colspan="4" class="l">暂无未分配费用</td></tr>'}</tbody></table></div>`)}</div>`
        : "";
      return `
        ${sec("01", "ERP 已登记费用与回款概览")}
        <div class="${kpiGridCls}">
          ${kpiBox(k.fee_rate_applicable === false ? "已确认费用总额（全司）" : "已确认费用总额", fmtYuanOrPending(k.total_fee_cents), feeRateSub, "", "o")}
          ${kpiBox("未分配公司级费用", fmtYuanOrPending(k.unallocated_fee_cents), "绝不强行均摊到单品", "", "y")}
          ${kpiBox("期间净销售额", k.net_sales_cents != null ? C.fmtYuan(k.net_sales_cents) : "—", "费用占比基准（剔除销退与赠品）", "", "b")}
          ${bankCard}
        </div>
        ${sec("02", "费用构成与发生走势")}
        <div class="grid g2">
          ${card("费用结构构成（按费用类型）", '<div id="ex-mix" class="ch s"></div>')}
          ${rightCard}
        </div>
        <div style="margin-top:14px">${card("期间费用发生日序走势", '<div id="ex-daily" class="ch s"></div>')}</div>
        ${extraUnalloc}
        <p class="sub" style="margin-top:12px">注：当前展示 ERP 内已登记费用单与银行账户入账；账外房租人工等支出及厂家返利台账待后续补录后自动展开。</p>
      `;
    }

    return `
      ${env.availability.status === "partial" ? missBox("部分费用与结算报表尚未接入", env.availability) : ""}
      ${sec("01", "费用与厂家返利总览", "金额按万规整 · 悬停查看精确到分原值")}
      <div class="grid g4">
        ${b.fees_ready ? moneyKpiBox(k.fee_rate_applicable === false ? "已确认费用总额（全司）" : "已确认费用总额", k.total_fee_cents, k.fee_rate_applicable === false ? "局部筛选下不计算全盘费销比" : `占净销售费用率 ${fmtPct(k.fee_rate_pct)}`, "", "o", { badgeText: k.fee_rate_applicable === false ? "全司口径" : `费率 ${fmtPct1(k.fee_rate_pct)}`, badgeCls: "p-o" }) : kpiBox("已确认费用总额", "待开通", "导入费用明细单后开通", "", "n")}
        ${b.fees_ready ? moneyKpiBox("未分配公司级费用", k.unallocated_fee_cents, "绝不强行均摊到单品", "", "y", { badgeText: "公司级单列", badgeCls: "p-y" }) : kpiBox("未分配公司级费用", "待开通", "导入费用明细单后开通", "", "n")}
        ${b.ledger_ready ? moneyKpiBox("厂家确认补偿", k.confirmed_comp_cents, `垫付 ${fmtMoneyText(k.advanced_cents)} · 应收 ${fmtMoneyText(k.receivable_cents)} · 实收 ${fmtMoneyText(k.received_cents)}`, "", "g", { badgeText: "返利补偿", badgeCls: "p-g" }) : kpiBox("厂家确认补偿 / 垫付", "待开通", "导入费用与返利台账后开通", "", "n")}
        ${b.ledger_ready ? moneyKpiBox("已冲减成本返利披露", k.cost_offset_cents, "已冲减成本部分不重复计入毛利二", "", "b", { badgeText: "防重复计数", badgeCls: "p-b" }) : kpiBox("已冲减成本返利披露", "待开通", "导入费用与返利台账后开通", "", "n")}
      </div>
      ${sec("02", "费用构成与商品投产比")}
      <div class="grid g2">
        ${card("费用结构构成（按费用类型）", '<div id="ex-mix" class="ch s"></div>')}
        ${card("分商品费用投产表", `<div class="tw"><table class="sticky-col"><thead><tr><th>商品名称</th><th>费用行数</th><th>净销售额</th><th>归属费用额</th><th>费销比</th></tr></thead><tbody>${skuRows || '<tr><td colspan="5" class="l">暂无归属到商品的费用</td></tr>'}</tbody></table></div>`, d.sku_roi_scope_note || "")}
      </div>
      <div class="grid g2" style="margin-top:14px">
        ${card("期间费用发生日序走势", '<div id="ex-daily" class="ch s"></div>')}
        ${card("未分配到商品的公司级费用（单列）", `<div class="tw"><table class="tbl-compact"><thead><tr><th>费用单</th><th>日期</th><th>费用类型</th><th>金额</th></tr></thead><tbody>${unallocRows || '<tr><td colspan="4" class="l">暂无未分配费用</td></tr>'}</tbody></table></div>`, "按原表如实单列，不强行均摊")}
      </div>
      <div style="margin-top:14px">${card("厂家返利与净额费用台账", `<div class="tw"><table class="sticky-col"><thead><tr><th>期间</th><th>交易方</th><th>事项</th><th>应收</th><th>实收</th><th>确认补偿</th><th>实际垫付</th><th>已冲减成本</th><th>凭据</th></tr></thead><tbody>${ldRows || '<tr><td colspan="9" class="l">暂无台账记录</td></tr>'}</tbody></table></div>`)}</div>
      <div style="margin-top:14px">${card("结算 — 扣费 — 银行回单三单追踪表", `<div class="tw"><table class="sticky-col"><thead><tr><th>结算单</th><th>结算方</th><th>结算额</th><th>费用额</th><th>到账额</th><th class="l">业务凭据</th><th class="l">费用单</th><th class="l">银行回单</th></tr></thead><tbody>${stRows || '<tr><td colspan="8" class="l">暂无结算单</td></tr>'}</tbody></table></div>`)}</div>
    `;
  }

  function mountExpensesRoiCharts(env) {
    if (env.availability.status === "locked") return;
    C.donut($("ex-mix"), { rows: env.data.fee_mix || [], formatValue: C.fmtYuan, centerTitle: "费用合计" });
    C.hbar($("ex-daily"), {
      rows: (env.data.daily_fee_series || []).map((x) => ({ label: x.date, value: x.amount_cents })),
      emptyText: "暂无费用日发生流水",
      maxBars: 31,
    });
  }

  let detailLinkInFlight = false;
  let tabRequestSeq = 0;

  async function loadActiveTab(giftPage = null) {
    const tab = state.activeTab;
    const seq = ++tabRequestSeq;
    overviewAlertSeq += 1;
    const main = $("ck-main");
    if (C && typeof C.disposeAll === "function") C.disposeAll();
    if (
      tab !== "distill-insights" &&
      global.SMBDistillInsights &&
      typeof global.SMBDistillInsights.closeOverlays === "function"
    ) {
      global.SMBDistillInsights.closeOverlays();
    }
    main.innerHTML = '<div class="loading-box">正在计算确定性指标…</div>';
    try {
      if (tab.startsWith("m:")) {
        const slug = tab.slice(2);
        const modEnv = await API.get(
          `/api/workbench/modules/${encodeURIComponent(slug)}/data`,
          state.filters,
        );
        if (seq !== tabRequestSeq || state.activeTab !== tab) return;
        const firstDisc =
          modEnv.widgets && modEnv.widgets.length ? modEnv.widgets[0].disclosure : null;
        renderDisclosure(firstDisc);
        const caps = (state.boot && state.boot.module_caps) || {};
        const mod = modEnv.module || {};
        const actions = [];
        const canEditThis =
          caps.can_publish ||
          (caps.can_create &&
            mod.created_by === (state.boot && state.boot.user_id) &&
            mod.status !== "published");
        if (canEditThis) {
          actions.push({
            label: "编辑积木与版本",
            primary: false,
            onClick: () => openModuleBuilder(slug, "compose"),
          });
        }
        if (caps.can_publish && mod.status !== "archived") {
          actions.push({
            label: "下架模块",
            primary: false,
            onClick: async () => {
              if (
                typeof global.confirm === "function" &&
                !global.confirm(
                  `确认将「${mod.title || slug}」从菜单栏下架吗？（下架后可随时在版本记录中回滚恢复）`,
                )
              ) {
                return;
              }
              try {
                await API.post(
                  `/api/workbench/modules/${encodeURIComponent(slug)}/archive`,
                  { expected_version: mod.spec_version, reason: "驾驶舱快速下架" },
                  { "If-Match": String(mod.spec_version) },
                );
                await refreshCustomModules(null, false);
              } catch (err) {
                openDrawer(
                  "模块下架失败",
                  `<p class="neg">${esc(err && err.message ? err.message : String(err))}</p>`,
                );
              }
            },
          });
        }
        if (global.SMBModuleRenderer) {
          global.SMBModuleRenderer.renderModuleEnvelope(main, modEnv, { actions });
        }
        return;
      }
      if (tab === "alerts") {
        const params = demoRoleParams(state.filters);
        if (canSeeFinanceUi()) params.gift_margin_page = giftPage || 1;
        const radarData = await API.get("/api/workbench/alerts", params);
        if (seq !== tabRequestSeq || state.activeTab !== tab) return;
        state.alertRadarData = radarData;
        updateAlertRadarNavBadge((radarData.summary && radarData.summary.active_count) || 0);
        renderDisclosure({
          cutoff_at: radarData.as_of_date,
          caliber_note:
            "数据自适应经营预警雷达（严格基于企业真实交易利润分布、单店自身复购中位周期与近30天动销流速确定性核算，零拍脑袋阈值）",
          note: "所有处置与白名单均受租户 RLS 保护并记入审计日志",
        });
        main.innerHTML = renderAlertRadarPage(radarData);
        mountAlertRadarPage(radarData);
        if (giftPage && $("ar-gift-margin")) {
          $("ar-gift-margin").open = true;
          $("ar-gift-margin").scrollIntoView({ block: "nearest" });
        }
        return;
      }
      if (tab === "target-profit" && global.SMBTargetProfit) {
        const tpQuery = global.SMBTargetProfit.buildRequestParams(state.filters, demoRoleParams({}));
        const tpEnv = await API.get("/api/workbench/target-profit", tpQuery);
        if (seq !== tabRequestSeq || state.activeTab !== tab) return;
        state.lastTabPayload = { tab, env: tpEnv };
        renderDisclosure(tpEnv.disclosure);
        global.SMBTargetProfit.render(main, tpEnv, {
          reload: () => loadActiveTab(),
          goTab,
          isDemo: isDemoContext(),
          role: (state.boot && state.boot.role) || "boss",
          queryParams: demoRoleParams(state.filters),
        });
        return;
      }
      if (tab === "distill-insights") {
        if (global.SMBDistillInsights && typeof global.SMBDistillInsights.render === "function") {
          const dsQuery = global.SMBDistillInsights.buildRequestParams(state.filters, demoRoleParams({}));
          const dsEnv = await API.get("/api/workbench/distill-insights", dsQuery);
          if (seq !== tabRequestSeq || state.activeTab !== tab) return;
          state.lastTabPayload = null;
          renderDisclosure(dsEnv.disclosure);
          global.SMBDistillInsights.render(main, dsEnv, {
            reload: () => loadActiveTab(),
            isDemo: isDemoContext(),
            role: (state.boot && state.boot.role) || "boss",
            openDetailLink: (docRef) => openDetailLinkGuarded(docRef, ""),
            openLockedTabGuide,
          });
        } else {
          main.innerHTML = `<div class="miss-box"><h4>无法加载「商圈与卖进」</h4><p>页面组件尚未就绪，请刷新后重试。</p></div>`;
        }
        return;
      }
      const env = await API.get(`/api/workbench/${tab}`, demoRoleParams(state.filters));
      if (seq !== tabRequestSeq || state.activeTab !== tab) return;
      state.lastTabPayload = { tab, env };
      renderDisclosure(env.disclosure);
      if (tab === "overview") {
        main.innerHTML = renderOverview(env);
        mountOverviewCharts(env);
      } else if (tab === "weekly") {
        main.innerHTML = renderWeekly(env);
        mountWeeklyCharts(env);
      } else if (tab === "operations") {
        main.innerHTML = renderOperations(env);
        mountOperationsCharts(env);
      } else if (tab === "products") {
        main.innerHTML = renderProducts(env);
        mountProductsCharts(env);
      } else if (tab === "efficiency") {
        main.innerHTML = renderEfficiency(env);
        mountEfficiencyCharts(env);
      } else if (tab === "data-ontology") {
        main.innerHTML = renderDataOntology(env);
        mountDataOntology();
      } else if (tab === "finance") {
        main.innerHTML = renderFinance(env);
        mountFinanceCharts(env);
      } else if (tab === "procurement") {
        main.innerHTML = renderProcurement(env);
        mountProcurementCharts(env);
      } else if (tab === "fulfillment") {
        main.innerHTML = renderFulfillment(env);
        mountFulfillmentCharts(env);
      } else if (tab === "expenses-roi") {
        main.innerHTML = renderExpensesRoi(env);
        mountExpensesRoiCharts(env);
      }
    } catch (err) {
      if (seq !== tabRequestSeq || state.activeTab !== tab) return;
      if (redirectToLoginIfUnauth(err)) return;
      const tabObj = ((state.boot && state.boot.tabs) || []).find((t) => t.id === tab);
      const tabLabel = bizTabTitle(tabObj || tab);
      main.innerHTML = `<div class="miss-box"><h4>无法加载「${esc(tabLabel)}」</h4><p>${esc(err.message)}</p></div>`;
    }
  }

  function redirectToLoginIfUnauth(err) {
    const isUnauth =
      err &&
      (err.status === 401 ||
        (err.status === 403 &&
          (!state.boot || /需要已认证|尚未登录|会话/.test(String(err.message || "")))));
    const demoMode =
      state.boot && typeof state.boot.is_demo === "boolean"
        ? state.boot.is_demo
        : Boolean(API && API.isDemoQuery);
    if (
      !demoMode &&
      isUnauth &&
      global.location &&
      typeof global.location.replace === "function"
    ) {
      const next = (global.location.pathname || "/cockpit") + (global.location.search || "");
      global.location.replace(`/login?next=${encodeURIComponent(next)}`);
      return true;
    }
    return false;
  }

  async function boot() {
    // 1. 恢复用户偏好的深浅主题（默认浅色商业 SaaS 主题）
    let savedTheme = "light";
    try {
      if (typeof global.localStorage !== "undefined" && global.localStorage) {
        const stored = global.localStorage.getItem("smb_cockpit_theme");
        if (stored === "dark" || stored === "light") savedTheme = stored;
      }
    } catch (_e) {
      savedTheme = "light";
    }
    applyTheme(savedTheme, false);

    const themeBtn = $("btn-theme-toggle");
    if (themeBtn) {
      themeBtn.addEventListener("click", () => {
        applyTheme(state.theme === "dark" ? "light" : "dark", true);
      });
    }

    const sbToggleBtn = $("btn-sb-toggle");
    const shellEl = $("ck-shell");
    const sbBackdrop = $("sb-backdrop");
    if (sbToggleBtn && shellEl && shellEl.classList) {
      sbToggleBtn.addEventListener("click", () => {
        const isNarrow = typeof global.innerWidth === "number" && global.innerWidth <= 960;
        if (isNarrow) {
          shellEl.classList.toggle("sb-open-mobile");
        } else {
          shellEl.classList.toggle("sb-collapsed");
          setTimeout(() => {
            if (C && typeof C.resizeAll === "function") C.resizeAll();
          }, 240);
        }
      });
    }
    if (sbBackdrop) {
      sbBackdrop.addEventListener("click", closeMobileSidebar);
    }

    const brandHome = $("sb-brand-home");
    if (brandHome) {
      brandHome.addEventListener("click", (ev) => {
        ev.preventDefault();
        goTab("overview");
        closeMobileSidebar();
      });
    }

    // 口径与截数顶栏弹窗
    const calBtn = $("btn-caliber-info");
    const calPop = $("caliber-popover");
    const calClose = $("btn-caliber-close");
    if (calBtn && calPop && calPop.classList) {
      calBtn.addEventListener("click", (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        const isHidden = calPop.classList.toggle("hidden");
        calBtn.setAttribute("aria-expanded", String(!isHidden));
      });
    }
    if (calClose && calPop && calPop.classList) {
      calClose.addEventListener("click", () => {
        calPop.classList.add("hidden");
        if (calBtn) calBtn.setAttribute("aria-expanded", "false");
      });
    }

    // AI 参谋快捷按钮
    const tbAiBtn = $("btn-tb-ai");
    if (tbAiBtn) {
      tbAiBtn.addEventListener("click", openAiAdvisorDrawer);
    }

    // 快捷时间胶囊（点击即切期）
    const timePillsHost = $("tb-time-pills");
    if (timePillsHost && typeof timePillsHost.querySelectorAll === "function") {
      timePillsHost.querySelectorAll("button[data-time-preset]").forEach((btn) => {
        btn.addEventListener("click", () => {
          applyQuickTimePreset(btn.dataset.timePreset || "default");
        });
      });
    }

    // 演示岗位视角切换（同步刷新背景预警、晨报、今日要办与参谋鸟对话，确保零跨岗残留）
    const roleSel = $("sb-role-select");
    if (roleSel) {
      roleSel.addEventListener("change", () => {
        state.demoRole = roleSel.value || "boss";
        state.alertRadarData = null;
        state.v2TodayActions = null;
        state.lastTabPayload = null;
        overviewAlertSeq += 1;
        if (C && typeof C.disposeAll === "function") C.disposeAll();
        closeDrawer();
        if (calPop && calPop.classList) calPop.classList.add("hidden");
        if (calBtn) calBtn.setAttribute("aria-expanded", "false");
        const navMoreWrap = $("nav-more-wrap");
        if (navMoreWrap && navMoreWrap.classList) navMoreWrap.classList.remove("open");
        const navCustomWrap = $("nav-custom-wrap");
        if (navCustomWrap && navCustomWrap.classList) navCustomWrap.classList.remove("open");
        closeMobileSidebar();
        updateRoleSidebarUi();
        if (global.SMBAIAdvisor && typeof global.SMBAIAdvisor.syncRole === "function") {
          global.SMBAIAdvisor.syncRole(state.demoRole);
        }
        renderNav();
        if (global.SMBTargetProfit && typeof global.SMBTargetProfit.resetTransientState === "function") {
          global.SMBTargetProfit.resetTransientState();
        }
        if (global.SMBDistillInsights && typeof global.SMBDistillInsights.resetTransientState === "function") {
          global.SMBDistillInsights.resetTransientState();
        }
        if (
          !canSeeDemoFinance() &&
          (state.activeTab === "finance" || state.activeTab === "expenses-roi")
        ) {
          goTab("overview");
          return;
        }
        loadActiveTab();
      });
    }

    $("drawer-close").addEventListener("click", closeDrawer);
    $("drawer-close-bg").addEventListener("click", closeDrawer);
    document.addEventListener("click", async (e) => {
      const target = e.target;
      const calWrap = $("caliber-pop-wrap");
      if (calPop && calPop.classList && calWrap && (!target || !target.closest || !target.closest("#caliber-pop-wrap"))) {
        calPop.classList.add("hidden");
        if (calBtn) calBtn.setAttribute("aria-expanded", "false");
      }
      const moreWrap = $("nav-more-wrap");
      if (moreWrap && (!target || !target.closest || !target.closest("#nav-more-wrap"))) {
        moreWrap.classList.remove("open");
      }
      const customWrap = $("nav-custom-wrap");
      if (customWrap && (!target || !target.closest || !target.closest("#nav-custom-wrap"))) {
        customWrap.classList.remove("open");
      }
      const wbGuideBtn = target && target.closest ? target.closest("button[data-wb-open-guide]") : null;
      if (wbGuideBtn) {
        const gTitle = wbGuideBtn.dataset.wbTitle || "待开通经营模块";
        const gTables = (wbGuideBtn.dataset.wbTables || "").split(",").filter(Boolean);
        openWorkBuddyGuide(
          gTitle,
          "由你们自己的 WorkBuddy 按项目规范校验表头、核对口径并安全导入后，对应视角自动点亮。",
          gTables,
        );
        return;
      }
      const wbCopyBtn = target && target.closest ? target.closest("button[data-wb-copy]") : null;
      if (wbCopyBtn) {
        const card = wbCopyBtn.closest(".wb-prompt-card");
        const pre = card ? card.querySelector(".wb-prompt-pre") : null;
        if (pre) {
          const ok = await copyTextToClipboard(pre.textContent || "");
          const orig = wbCopyBtn.textContent;
          wbCopyBtn.textContent = ok ? "✅ 已复制，粘贴给 WorkBuddy" : "请手动全选下方指令复制";
          setTimeout(() => {
            wbCopyBtn.textContent = orig;
          }, 2500);
        }
        return;
      }
      const a = target && target.closest ? target.closest("a.doc-link[data-doc-ref]") : null;
      if (!a) return;
      e.preventDefault();
      const previewRoot = a.closest ? a.closest("#mb-live-preview") : null;
      if (previewRoot) {
        let tip = previewRoot.querySelector(".mb-preview-detail");
        if (!tip) {
          tip = document.createElement("div");
          tip.className = "mb-preview-detail";
          previewRoot.insertBefore(tip, previewRoot.firstChild);
        }
        tip.textContent = `预览态下已锁定原单穿透（单据：${a.textContent || a.dataset.docRef}），避免覆盖当前草稿；确认上架到菜单栏后即可点击查看完整原单明细。`;
        return;
      }
      if (detailLinkInFlight) return;
      detailLinkInFlight = true;
      try {
        await openDetailLinkGuarded(a.dataset.docRef, a.getAttribute("href"));
      } finally {
        detailLinkInFlight = false;
      }
    });

    const moreBtn = $("btn-more-filters");
    const advEl = $("flt-advanced");
    if (moreBtn && advEl) {
      moreBtn.addEventListener("click", () => {
        const isCollapsed = advEl.classList.toggle("collapsed");
        moreBtn.setAttribute("aria-expanded", String(!isCollapsed));
        if (moreBtn.classList) moreBtn.classList.toggle("active", !isCollapsed);
        moreBtn.innerHTML = `<span>${isCollapsed ? "筛选" : "收起"}</span><span id="flt-active-dot" class="flt-dot hidden">0</span><span class="tb-caret">${isCollapsed ? "▾" : "▴"}</span>`;
        updateAdvancedFilterDot();
      });
    }

    $("flt-dim").addEventListener("change", () => {
      syncDimNodes();
    });

    $("flt-month").addEventListener("change", () => {
      const v = $("flt-month").value;
      if (v.startsWith("month:")) {
        const [y, m] = v.slice(6).split("-").map(Number);
        const start = `${y}-${String(m).padStart(2, "0")}-01`;
        const ny = m === 12 ? y + 1 : y;
        const nm = m === 12 ? 1 : m + 1;
        const end = `${ny}-${String(nm).padStart(2, "0")}-01`;
        $("flt-ps").value = start;
        $("flt-pe").value = end;
        state.filters.preset = "";
        state.timePreset = "";
        syncTimePillsUi();
      } else if (v === "7d" || v === "30d") {
        state.filters.preset = v;
        state.timePreset = v === "30d" ? "30d" : "";
        $("flt-ps").value = "";
        $("flt-pe").value = "";
        syncTimePillsUi();
      } else {
        state.filters.preset = "";
      }
    });

    $("btn-apply").addEventListener("click", () => {
      if (!state.boot) {
        if (!redirectToLoginIfUnauth({ status: 401 })) {
          $("ck-main").innerHTML = '<div class="miss-box"><h4>尚未登录或会话已过期</h4><p>请先登录员工账号后再刷新看板。</p><p style="margin-top:10px"><a class="btn-primary" href="/login?next=/cockpit">前往员工账号登录</a></p></div>';
        }
        return;
      }
      state.filters.period_start = $("flt-ps").value;
      state.filters.period_end = $("flt-pe").value;
      state.filters.dim_key = $("flt-dim").value;
      state.filters.dim_node = $("flt-node").value;
      state.filters.dimension_as_of = $("flt-dim-asof").value;
      state.filters.warehouse = $("flt-wh").value;
      state.filters.category = $("flt-cat").value;
      state.filters.sku = $("flt-sku").value;
      updateAdvancedFilterDot();
      updateHeaderMeta();
      if (advEl && advEl.classList) advEl.classList.add("collapsed");
      if (moreBtn && moreBtn.classList) {
        moreBtn.classList.remove("active");
        moreBtn.setAttribute("aria-expanded", "false");
        moreBtn.innerHTML = '<span>筛选</span><span id="flt-active-dot" class="flt-dot hidden">0</span><span class="tb-caret">▾</span>';
        updateAdvancedFilterDot();
      }
      loadActiveTab();
    });

    $("btn-reset").addEventListener("click", () => {
      if (!state.boot) {
        redirectToLoginIfUnauth({ status: 401 });
        return;
      }
      $("flt-month").value = "";
      $("flt-dim").value = "";
      syncDimNodes();
      $("flt-node").value = "";
      $("flt-wh").value = "";
      $("flt-cat").value = "";
      $("flt-sku").value = "";
      $("flt-dim-asof").value = "event_date";
      const f = state.boot.filters;
      $("flt-ps").value = f.default_period_start;
      $("flt-pe").value = f.default_period_end;
      state.timePreset = "default";
      state.filters.preset = "";
      state.filters.period_start = f.default_period_start;
      state.filters.period_end = f.default_period_end;
      state.filters.dim_key = "";
      state.filters.dim_node = "";
      state.filters.warehouse = "";
      state.filters.category = "";
      state.filters.sku = "";
      state.filters.dimension_as_of = "event_date";
      syncTimePillsUi();
      updateAdvancedFilterDot();
      updateHeaderMeta();
      loadActiveTab();
    });

    try {
      const mobileBanner = $("ck-mobile-banner");
      const gotoMobileBtn = $("btn-goto-mobile");
      const dismissMobileBtn = $("btn-dismiss-mobile-banner");
      const mobileHref =
        typeof API.buildSwitchUrl === "function"
          ? API.buildSwitchUrl("/cockpit/m")
          : API.withDemo("/cockpit/m");
      if (gotoMobileBtn) gotoMobileBtn.setAttribute("href", mobileHref);
      const hdMobLink = $("hd-mobile-link");
      if (hdMobLink) hdMobLink.setAttribute("href", mobileHref);
      if (mobileBanner) {
        let dismissed = false;
        try {
          dismissed = Boolean(
            global.sessionStorage && global.sessionStorage.getItem("smb_mobile_banner_dismissed") === "1",
          );
        } catch (_e) {
          dismissed = false;
        }
        if (!dismissed && mobileBanner.classList) mobileBanner.classList.remove("hidden");
        if (dismissMobileBtn) {
          dismissMobileBtn.addEventListener("click", () => {
            if (mobileBanner.classList) mobileBanner.classList.add("hidden");
            try {
              if (global.sessionStorage) global.sessionStorage.setItem("smb_mobile_banner_dismissed", "1");
            } catch (_e) {
              /* ignore */
            }
          });
        }
      }

      state.boot = await API.get("/api/workbench/bootstrap");
      if (API && typeof API.setServerDemoMode === "function") {
        API.setServerDemoMode(state.boot && state.boot.is_demo);
      }
      $("hd-identity").textContent = `${state.boot.tenant_source} · ${state.boot.user_id} (${state.boot.role})`;
      if ($("hd-v2-link")) $("hd-v2-link").href = API.withDemo("/v2");
      $("hd-legacy-link").href = API.withDemo("/");
      populateFilters();
      updateHeaderMeta();
      renderNav();
      loadActiveTab();
      if (global.SMBAdminUsers && typeof global.SMBAdminUsers.initHeader === "function") {
        global.SMBAdminUsers.initHeader(openDrawer);
      }
      if (global.SMBMobileQr && typeof global.SMBMobileQr.initHeader === "function") {
        global.SMBMobileQr.initHeader(openDrawer);
      }
      if (global.SMBAiWorkbench && typeof global.SMBAiWorkbench.initHeader === "function") {
        global.SMBAiWorkbench.initHeader(openDrawer);
      }
      if (global.SMBAIAdvisor && typeof global.SMBAIAdvisor.init === "function") {
        global.SMBAIAdvisor.init({
          getRole: () => (isDemoContext() ? state.demoRole : (state.boot && state.boot.role) || "boss"),
          isDemo: () => isDemoContext(),
          getFilters: () => state.filters,
          goTab: (tabId) => goTab(tabId),
          openAttribution: (sku, scopeFilters) => openAttributionDrawer(sku || "", "", scopeFilters),
          openReceipt: async (docRef) => {
            if (!docRef) return;
            await openDetailLinkGuarded(docRef, "");
          },
          openErpGuide: () => {
            openWorkBuddyGuide(
              "接入自家 ERP 与扩展经营报表",
              "通过 WorkBuddy 按规范核对表头与口径后安全导入，全视角自动点亮。",
              ["std_sales_orders", "std_sales_order_lines", "std_inventory_snapshots"],
            );
          },
        });
      }
      if (global.SMBUpdatesCenter && typeof global.SMBUpdatesCenter.initHeader === "function") {
        global.SMBUpdatesCenter.initHeader(openDrawer, async () => {
          state.boot = await API.get("/api/workbench/bootstrap");
          renderNav();
        });
      }
    } catch (err) {
      if ($("hd-identity")) $("hd-identity").textContent = "未登录";
      if (!API.isDemoQuery) {
        try {
          const stResp = await fetch("/api/auth/status", { credentials: "same-origin" });
          if (stResp.ok) {
            const st = await stResp.json();
            if (st && st.needs_setup) {
              window.location.replace("/setup");
              return;
            }
          }
        } catch (_stErr) {
          /* ignore and fall through */
        }
      }
      if (redirectToLoginIfUnauth(err)) return;
      $("ck-main").innerHTML = `<div class="miss-box"><h4>尚未登录或会话已过期</h4><p>${esc(err.message)}。</p><p style="margin-top:10px;display:flex;gap:10px;flex-wrap:wrap"><a class="btn-primary" href="/login?next=/cockpit">前往员工账号登录</a><a class="btn-ghost" href="/setup">首次开箱初始化</a><a class="btn-ghost" href="/cockpit?demo=1">打开只读演示数据</a></p></div>`;
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})(window);
