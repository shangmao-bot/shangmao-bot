"""Phase 5 前端静态脚本回归测试（CK-05/07/08/09/11/16/17/18/20）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_MODIFIED_JS = [
    "src/shangmao/api/static/cockpit/api.js",
    "src/shangmao/api/static/cockpit/target_profit.js",
    "src/shangmao/api/static/radar/radar.js",
    "src/shangmao/api/static/v2/v2_app.js",
    "src/shangmao/api/static/cockpit/mobile/mobile_app.js",
    "src/shangmao/api/static/cockpit/app.js",
]


def test_p5_all_modified_js_pass_node_syntax_and_zero_innerhtml() -> None:
    for rel in _MODIFIED_JS:
        path = REPO_ROOT / rel
        res = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
        assert res.returncode == 0, f"node --check 失败 {rel}: {res.stderr}"

    for safe_rel in (
        "src/shangmao/api/static/cockpit/target_profit.js",
        "src/shangmao/api/static/radar/radar.js",
        "src/shangmao/api/static/cockpit/mobile/mobile_app.js",
    ):
        txt = (REPO_ROOT / safe_rel).read_text(encoding="utf-8")
        assert ".innerHTML" not in txt, f"{safe_rel} 严禁使用 .innerHTML"
        assert "eval(" not in txt, f"{safe_rel} 严禁使用 eval("


def test_p5_target_profit_js_ime_and_modal_regressions() -> None:
    src = (REPO_ROOT / "src/shangmao/api/static/cockpit/target_profit.js").read_text(
        encoding="utf-8"
    )
    assert "tp-brand-table-host" in src
    assert "compositionstart" in src
    assert "compositionend" in src
    assert "isComposing" in src
    assert "renderBrandTableArea" in src
    assert "fee_counterparty" in src
    assert "std_source" in src

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
function makeEl(tag) {
  return {
    tagName: String(tag || "div").toUpperCase(),
    className: "",
    textContent: "",
    value: "",
    type: "",
    checked: false,
    disabled: false,
    children: [],
    listeners: {},
    style: {},
    dataset: {},
    attributes: {},
    classList: {
      add() {},
      remove() {},
      toggle() {},
    },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    addEventListener(ev, fn) {
      this.listeners[ev] = this.listeners[ev] || [];
      this.listeners[ev].push(fn);
    },
    appendChild(ch) {
      this.children.push(ch);
      return ch;
    },
    replaceChildren(...args) {
      this.children = args.slice();
    },
    querySelector(sel) {
      if (sel === ".tp-brand-table-host") return findByClass(this, "tp-brand-table-host");
      return null;
    },
    focus() { sandbox.focusCount += 1; },
    setSelectionRange() {},
  };
}
function findByClass(node, cls) {
  if (!node) return null;
  if (String(node.className || "").split(/\s+/).includes(cls)) return node;
  for (const c of (node.children || [])) {
    const hit = findByClass(c, cls);
    if (hit) return hit;
  }
  return null;
}
const document = {
  createElement: makeEl,
  createDocumentFragment: () => makeEl("frag"),
  getElementById: () => null,
};
const sandbox = {
  window: {
    SMBAPI: {
      get: async () => ({}),
      post: async () => ({}),
      escHtml: (s) => String(s || ""),
      isDemoQuery: false,
    },
    SMBCharts: null,
  },
  document,
  focusCount: 0,
  Number,
  String,
  Boolean,
  Array,
  Object,
  JSON,
  Set,
  Math,
  Date,
  console,
  encodeURIComponent,
};
sandbox.window.document = document;
sandbox.global = sandbox;
vm.runInNewContext(src, sandbox);
const container = makeEl("div");
const payload = {
  view_mode: "ops",
  anchor_period: "2026-10",
  window_type: "month_progress",
  remaining_days: 5,
  target_period_status: "ready",
  unattributed_header_only_cents: 0,
  brands: [
    {
      brand_key: "cat:饮料",
      brand_display: "饮料品牌A",
      brand_source: "erp_brand",
      category_label: "饮料",
      owner_name: "张三",
      completion_pct: 80,
      net_sales_actual_cents: 10000,
      non_finance_risk_code: "normal",
      non_finance_risk_label: "进度正常",
      latest_decision: { decision: "push", summary: "主推" },
    },
    {
      brand_key: "cat:零食",
      brand_display: "零食品牌B",
      brand_source: "erp_brand",
      category_label: "零食",
      owner_name: "李四",
      completion_pct: 50,
      net_sales_actual_cents: 5000,
      non_finance_risk_code: "normal",
      non_finance_risk_label: "进度正常",
    },
  ],
  team_goals: [],
  unallocated_by_brand: [],
  orphaned_brand_keys: [],
};
sandbox.window.SMBTargetProfit.render(
  container,
  {
    tab: "target-profit",
    data: payload,
    availability: { status: "ready", missing_tables: [] },
  },
  {
    role: "ops",
    canEdit: false,
    api: sandbox.window.SMBAPI,
  }
);
function collectInputs(node, out = []) {
  if (node.tagName === "INPUT") out.push(node);
  (node.children || []).forEach((c) => collectInputs(c, out));
  return out;
}
function collectText(node, out = []) {
  if (node.textContent) out.push(node.textContent);
  (node.children || []).forEach((c) => collectText(c, out));
  return out;
}
function findScrollTop(node, cls) {
  return findByClass(node, cls);
}
const inputs = collectInputs(container);
const searchInp = inputs[0];
if (!searchInp) throw new Error("missing searchInp");
searchInp.value = "饮";
(searchInp.listeners.compositionstart || []).forEach((fn) => fn({}));
(searchInp.listeners.input || []).forEach((fn) => fn({ isComposing: true }));
const host = findByClass(container, "tp-brand-table-host");
if (!host) throw new Error("missing tp-brand-table-host");
// During composition, table should stay unfiltered (2 rows)
const beforeEnd = collectText(host).join("|");
if (!beforeEnd.includes("零食品牌B")) {
  throw new Error("filtered prematurely during IME composition");
}
(searchInp.listeners.compositionend || []).forEach((fn) => fn({}));
const afterEnd = collectText(host).join("|");
if (!afterEnd.includes("饮料品牌A") || afterEnd.includes("零食品牌B")) {
  throw new Error("table did not filter after compositionend: " + afterEnd);
}
if (!afterEnd.includes("主推")) {
  throw new Error("ops latest_decision badge missing: " + afterEnd);
}
if (afterEnd.includes("未设缺口")) {
  throw new Error("ops drawer/table leaked finance missing text");
}
"""
    tp_js = str(REPO_ROOT / "src/shangmao/api/static/cockpit/target_profit.js")
    proc = subprocess.run(
        ["node", "-e", node_script, tp_js],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_p5_radar_js_filtered_csv_and_401_and_retry() -> None:
    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const elems = {};
function makeEl(id, tag = "div") {
  return {
    id,
    tagName: tag.toUpperCase(),
    className: "",
    textContent: "",
    value: "",
    href: "",
    download: "",
    children: [],
    listeners: {},
    classList: {
      add() {},
      remove() {},
      toggle() {},
    },
    setAttribute() {},
    getAttribute() { return ""; },
    addEventListener(ev, fn) {
      this.listeners[ev] = this.listeners[ev] || [];
      this.listeners[ev].push(fn);
    },
    appendChild(c) { this.children.push(c); return c; },
    replaceChildren(...a) { this.children = a.slice(); },
    click() { sandbox.clickedDownload = this.download; },
  };
}
[
  "radar-search", "radar-list-host", "radar-modal", "radar-modal-title",
  "radar-modal-body", "btn-modal-close", "btn-radar-refresh", "btn-radar-bleed",
  "btn-radar-activate", "btn-radar-export", "radar-mode-pill",
  "radar-disclosure-text", "kpi-funnel", "kpi-gap", "kpi-restock", "kpi-churn"
].forEach((id) => { elems[id] = makeEl(id, id === "radar-search" ? "input" : "div"); });
let blobTexts = [];
let revokedAfterTimeout = false;
let domReadyCb = null;
const tabBtn = makeEl("tab-restock", "button");
tabBtn.getAttribute = (k) => (k === "data-list" ? "restock_due" : "");
const document = {
  getElementById: (id) => elems[id] || makeEl(id),
  querySelectorAll: (sel) => (sel === ".r-tab" ? [tabBtn] : []),
  createElement: (tag) => makeEl("", tag),
  createDocumentFragment: () => makeEl("", "frag"),
  addEventListener: (ev, fn) => { if (ev === "DOMContentLoaded") domReadyCb = fn; },
};
let redirectedUrl = null;
let fetchImpl = async () => ({ status: 200, ok: true, json: async () => ({}) });
const sandbox = {
  window: {
    location: {
      search: "",
      pathname: "/radar",
      replace(u) { redirectedUrl = u; },
    },
  },
  document,
  URL: {
    createObjectURL: () => "blob:test-1",
    revokeObjectURL: () => { revokedAfterTimeout = true; },
  },
  Blob: class { constructor(parts) { blobTexts.push(parts.join("")); } },
  setTimeout: (fn) => { sandbox.timeoutScheduled = fn; },
  fetch: (url, opts) => fetchImpl(url, opts),
  URLSearchParams,
  console,
  encodeURIComponent,
  alert: (m) => { sandbox.lastAlert = m; },
};
vm.runInNewContext(src, sandbox);
(async () => {
  fetchImpl = async (url) => {
    if (String(url).includes("/summary")) {
      return {
        status: 200,
        ok: true,
        json: async () => ({
          run_mode: "local_fallback",
          capabilities: {},
          funnel: {},
          list_counts: {},
        }),
      };
    }
    return {
      status: 200,
      ok: true,
      json: async () => ({
        items: [
          {
            entity_key: "S1",
            action_tier: "strong_evidence",
            region_label: "城东",
            payload: { store_name: "好又多", product_name: "可乐", reason_text: "A" },
          },
          {
            entity_key: "S2",
            action_tier: "watch",
            region_label: "城西",
            payload: { store_name: "美宜佳", product_name: "雪碧", reason_text: "B" },
          },
        ],
      }),
    };
  };
  await domReadyCb();
  elems["radar-search"].value = "好又多";
  (elems["btn-radar-export"].listeners.click || []).forEach((fn) => fn());
  if (!blobTexts[0] || !blobTexts[0].includes("好又多") || blobTexts[0].includes("美宜佳")) {
    throw new Error("CSV export did not match search filter: " + blobTexts[0]);
  }
  if (!sandbox.timeoutScheduled || revokedAfterTimeout) {
    throw new Error("revokeObjectURL was not deferred via setTimeout");
  }
  sandbox.timeoutScheduled();
  if (!revokedAfterTimeout) throw new Error("deferred revoke did not run");

  // 500 error in loadList renders retry button safely
  fetchImpl = async () => ({ status: 500, ok: false, json: async () => ({ detail: "boom" }) });
  await (tabBtn.listeners.click || [])[0]();
  const hostText = JSON.stringify(elems["radar-list-host"].children);
  if (!hostText.includes("点击重试")) {
    throw new Error("loadList failure did not render retry button: " + hostText);
  }

  // 401 redirects to /login?next=/radar
  fetchImpl = async () => ({ status: 401, ok: false, json: async () => ({}) });
  await (elems["btn-radar-refresh"].listeners.click || [])[0]();
  if (redirectedUrl !== "/login?next=%2Fradar") {
    throw new Error("wrong 401 redirect: " + redirectedUrl);
  }
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(REPO_ROOT / "src/shangmao/api/static/radar/radar.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_p5_v2_mobile_and_desktop_app_js_regressions() -> None:
    v2_src = (REPO_ROOT / "src/shangmao/api/static/v2/v2_app.js").read_text(encoding="utf-8")
    assert "default_as_of_date" in v2_src
    assert "redirectToLoginIfUnauth" in v2_src

    mob_src = (REPO_ROOT / "src/shangmao/api/static/cockpit/mobile/mobile_app.js").read_text(
        encoding="utf-8"
    )
    assert "redirectToLoginIfUnauth" in mob_src
    assert "scopeUnsupported" in mob_src
    assert "移动端展示前 12 个重点品牌" in mob_src

    app_src = (REPO_ROOT / "src/shangmao/api/static/cockpit/app.js").read_text(encoding="utf-8")
    assert "API.isDemoMode" not in app_src
    assert "API.isDemoQuery" in app_src
    assert "profit_loss_impact_cents" in app_src
    assert "部分交易成本待核" in app_src
    mobile = REPO_ROOT / "src/shangmao/api/static/cockpit/mobile/mobile_views.js"
    for page in (app_src, mobile.read_text(encoding="utf-8")):
        assert "交易成本待核，请核对原单" in page
        assert "补齐进价解锁毛利" not in page
    assert "scopeUnsupported" in app_src
