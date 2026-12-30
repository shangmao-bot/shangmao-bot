"""WO-54 Wave 2C 前端安全、三态与竞态状态机回归测试（W8-01 ~ W8-09）。"""
# ruff: noqa: E501

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
STATIC = REPO_ROOT / "src" / "shangmao" / "api" / "static"
COCKPIT = STATIC / "cockpit"

MODIFIED_JS = [
    COCKPIT / "api.js",
    COCKPIT / "app.js",
    COCKPIT / "ai_advisor.js",
    COCKPIT / "unified_nav.js",
    COCKPIT / "mobile" / "mobile_app.js",
    COCKPIT / "mobile" / "mobile_views.js",
    STATIC / "v2" / "v2_app.js",
    STATIC / "v2" / "v2_evolution.js",
    STATIC / "radar" / "radar.js",
]


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.fail("前端行为测试要求本机安装 node（禁止静默跳过导致 0 覆盖假绿）")
    return node


def _run_node(script: str, *paths: Path) -> str:
    proc = subprocess.run(
        [_node(), "-e", script, *[str(p) for p in paths]],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node 失败:\nSTDOUT={proc.stdout}\nSTDERR={proc.stderr}"
    return proc.stdout


def _src(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_wo54_wave2c_js_syntax_target_profit_zero_innerhtml_and_zero_cdn() -> None:
    node = _node()
    for path in [*MODIFIED_JS, COCKPIT / "target_profit.js"]:
        res = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        assert res.returncode == 0, f"node --check 失败 {path}: {res.stderr}"

    tp_src = _src(COCKPIT / "target_profit.js")
    assert not re.search(r"\.innerHTML\b", tp_src)
    for pat in (
        r"\.outerHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\s*\(",
        r"\bdocument\.write\s*\(",
        r"javascript:",
    ):
        assert not re.search(pat, tp_src, flags=re.IGNORECASE), f"target_profit.js 违规: {pat}"

    for path in [*MODIFIED_JS, COCKPIT / "target_profit.js"]:
        text = _src(path)
        assert not re.search(
            r'(?:src|href)\s*=\s*["\']https?://', text, flags=re.IGNORECASE
        ), f"{path.name} 存在外部静态资源链接"
        assert not re.search(
            r'@import\s+url\(\s*["\']?https?://', text, flags=re.IGNORECASE
        ), f"{path.name} 存在外部 CSS 引用"


def test_wo54_w8_01_static_and_api_server_demo_mode() -> None:
    api_src = _src(COCKPIT / "api.js")
    app_src = _src(COCKPIT / "app.js")
    mobile_src = _src(COCKPIT / "mobile" / "mobile_app.js")
    v2_src = _src(STATIC / "v2" / "v2_app.js")
    evo_src = _src(STATIC / "v2" / "v2_evolution.js")
    radar_src = _src(STATIC / "radar" / "radar.js")
    nav_src = _src(COCKPIT / "unified_nav.js")

    assert "function setServerDemoMode" in api_src
    assert "function isDemoActive" in api_src
    assert "if (!isDemoActive()) return url;" in api_src
    assert "setServerDemoMode," in api_src
    assert 'String(state.boot.user_id).includes("demo")' not in app_src
    assert ".includes(\"demo\")" not in app_src
    assert 'typeof state.boot.is_demo === "boolean"' in app_src
    assert "API.setServerDemoMode(state.boot && state.boot.is_demo)" in app_src
    assert 'typeof boot.is_demo === "boolean"' in mobile_src
    assert "setServerDemoMode(state.boot && state.boot.is_demo)" in mobile_src
    assert "(state.boot && state.boot.is_demo) || API().isDemoQuery" not in mobile_src
    assert "applyServerDemoMode(boot && boot.is_demo)" in v2_src
    assert "api.isDemoActive" in evo_src
    assert "serverDemoMode = data.is_demo" in radar_src
    assert "serverDemoMode = me.is_demo" in nav_src

    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const loc = { search: '?demo=1', href: 'http://localhost/cockpit?demo=1', pathname: '/cockpit' };
const sandbox = {
  URLSearchParams,
  document: { querySelector: () => null },
  setTimeout,
  clearTimeout,
  fetch: async () => ({ ok: true, status: 200, headers: { get: () => null }, json: async () => ({}) }),
  window: null,
};
sandbox.window = {
  location: loc,
  history: { replaceState() {} },
  addEventListener() {},
};
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
vm.runInContext(src, sandbox);
const API = sandbox.window.SMBAPI;
function assert(cond, msg) { if (!cond) throw new Error(msg); }
assert(API.isDemoQuery === true, 'query demo should be true');
assert(API.isDemoActive() === true, 'initial active demo should be true');
assert(API.withDemo('/api/x') === '/api/x?demo=1', 'withDemo should append before server mode known');
API.setServerDemoMode(false);
assert(API.isDemoActive() === false, 'server false must override query');
assert(API.withDemo('/api/x') === '/api/x', 'withDemo must not append when server false');
assert(API.withDemo('/api/x?a=1') === '/api/x?a=1', 'withDemo must not append existing query');
assert(API.buildSwitchUrl('/cockpit/m') === '/cockpit/m', 'switch url must drop demo when server false: ' + API.buildSwitchUrl('/cockpit/m'));
API.setServerDemoMode(true);
assert(API.withDemo('/api/x') === '/api/x?demo=1', 'server true appends demo=1');
assert(API.buildSwitchUrl('/cockpit/m').includes('demo=1'), 'server true switch keeps demo=1');
API.setServerDemoMode(undefined);
assert(API.isDemoActive() === true, 'unknown resets to query fallback');
console.log('W8_01_API_OK');
"""
    out = _run_node(script, COCKPIT / "api.js")
    assert "W8_01_API_OK" in out


_APP_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const els = Object.create(null);
const navButtons = {};
const T = {};
let tempSeq = 0;

function makeBase(id) {
  const node = {
    id: id || '',
    value: '',
    disabled: false,
    href: '',
    checked: false,
    textContent: '',
    _innerHTML: '',
    dataset: {},
    style: {},
    options: [],
    listeners: {},
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, f) {
        if (f === true) { this._set.add(c); return true; }
        if (f === false) { this._set.delete(c); return false; }
        if (this._set.has(c)) { this._set.delete(c); return false; }
        this._set.add(c);
        return true;
      },
      contains(c) { return this._set.has(c); },
    },
    set innerHTML(v) { this._innerHTML = String(v); },
    get innerHTML() { return this._innerHTML; },
    setAttribute() {},
    getAttribute() { return null; },
    appendChild() { return arguments[0]; },
    removeChild() {},
    replaceChildren() {},
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    querySelectorAll() { return []; },
    querySelector() { return null; },
    focus() {},
    contains() { return false; },
    closest() { return null; },
  };
  return node;
}

function makeEl(id) {
  if (els[id]) return els[id];
  const node = makeBase(id);
  if (id === 'ck-nav') {
    node.querySelectorAll = function (sel) {
      if (sel === 'button[data-tab]') {
        const html = this._innerHTML || '';
        const ids = [];
        const re = /data-tab="([^"]+)"/g;
        let m;
        while ((m = re.exec(html))) {
          if (!ids.includes(m[1])) ids.push(m[1]);
        }
        return ids.map((tabId) => {
          const btn = makeBase('_navbtn_' + tabId + '_' + (++tempSeq));
          btn.dataset.tab = tabId;
          navButtons[tabId] = btn;
          return btn;
        });
      }
      return [];
    };
  }
  els[id] = node;
  return node;
}

function makeCharts() {
  const noop = () => {};
  return {
    disposeAll() { sandbox.__disposeCount = (sandbox.__disposeCount || 0) + 1; },
    disposeInside: noop,
    fmtYuan: (v) => (v == null ? '待核' : '¥' + (Number(v) / 100).toFixed(2)),
    fmtWan: (v) => (v == null ? '待核' : '¥' + (Number(v) / 1000000).toFixed(2) + '万'),
    fmtShortYuan: (v) => String(v),
    fmtPct: (v) => (v == null ? '待核' : String(v)),
    hbar: noop, gauge: noop, donut: noop, sankey: noop, heatmap: noop, barLine: noop,
    scatterQuadrant: noop, pareto: noop, waterfall: noop, funnelCompare: noop, line: noop,
    resizeAll: noop,
  };
}

const docListeners = {};
const requests = [];
async function handleRequest(rec) {
  __FETCH_BODY__
}
const fetchMock = async (url, opts) => {
  const u = String(url);
  const parsed = new URL(u, 'http://localhost');
  const rec = { url: u, path: parsed.pathname, search: parsed.searchParams, opts: opts || {} };
  requests.push(rec);
  return {
    ok: true,
    status: 200,
    headers: { get: () => null },
    json: async () => (await handleRequest(rec)),
  };
};

const sandbox = {
  Promise, setTimeout, clearTimeout, Date, Math, Number, String, Boolean, Array, Object,
  JSON, Set, Map, RegExp, Error, console,
  URL, URLSearchParams, encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isNaN,
  document: {
    documentElement: { setAttribute() {} },
    body: makeBase('body'),
    getElementById: (id) => makeEl(id),
    createElement: (tag) => makeBase('_tmp_' + tag + '_' + (++tempSeq)),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  },
  fetch: fetchMock,
  localStorage: { getItem: () => null, setItem() {} },
  sessionStorage: { getItem: () => null, setItem() {} },
  location: { search: __SEARCH__, href: __HREF__, pathname: '/cockpit', replace() {}, assign() {} },
  history: { replaceState() {} },
  scrollTo() {},
  innerWidth: 1280,
  innerHeight: 800,
  SMBCharts: makeCharts(),
  SMBAPI: null,
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
const flush = async (n) => {
  for (let i = 0; i < (n || 12); i++) await Promise.resolve();
  await new Promise((r) => setTimeout(r, 8));
};
const lastReq = (path) => {
  const hits = requests.filter((r) => r.path === path);
  return hits[hits.length - 1] || null;
};
(async () => {
  __SCENARIO__
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });
"""


def _run_app_script(fetch_body: str, scenario: str, *, search: str = "") -> str:
    script = (
        _APP_HARNESS.replace("__FETCH_BODY__", fetch_body)
        .replace("__SEARCH__", json.dumps(search))
        .replace("__HREF__", json.dumps("http://localhost/cockpit" + search))
        .replace("__SCENARIO__", scenario)
    )
    return _run_node(script, COCKPIT / "api.js", COCKPIT / "app.js")


_BOOT_BASE = r"""
const tabsAll = [
  { id: 'overview', title: '总览', status: 'ready', badge_count: 0, badge_level: 'info' },
  { id: 'products', title: '商品动销', status: 'ready', badge_count: 0, badge_level: 'info' },
  { id: 'efficiency', title: '人效排行', status: 'ready', badge_count: 0, badge_level: 'info' },
  { id: 'weekly', title: '周度', status: 'ready', badge_count: 0, badge_level: 'info' },
  { id: 'procurement', title: '库存与采购', status: 'ready', badge_count: 0, badge_level: 'info' },
  { id: 'alerts', title: '经营预警', status: 'ready', badge_count: 0, badge_level: 'info' },
  { id: 'target-profit', title: '目标与毛利', status: 'ready', badge_count: 0, badge_level: 'info' },
];
function bootFixture(isDemo, userId) {
  return {
    tenant_source: isDemo ? '演示数据' : '企业数据',
    user_id: userId || (isDemo ? 'demo-user' : 'owner'),
    role: 'boss',
    is_demo: !!isDemo,
    coverage_summary: { history_days: 30, date_range: ['2026-10-01', '2026-10-31'], quarantine_pending_rows: 0 },
    filters: {
      default_period_start: '2026-10-01',
      default_period_end: '2026-11-01',
      months: [],
      dimensions: [],
      warehouses: [],
      categories: [],
      skus: [],
    },
    tabs: tabsAll,
    custom_modules: [],
    module_caps: {},
  };
}
const overviewEnv = {
  availability: { status: 'ready', missing_tables: [], missing_dimensions: [] },
  disclosure: {},
  data: {
    verdict: 'OVERVIEW_MARKER',
    kpi: {
      net_sales_cents: 1000000, gross_sales_cents: 1000000, returns_cents: 0, return_rate_pct: 0,
      return_coverage_status: 'complete', valid_order_count: 1, active_store_count: 1,
      active_sku_count: 1, gross_profit_one_cents: 200000, gross_margin_one_pct: 20,
      covered_cost_rows: 1, total_cost_rows: 1, cost_coverage_status: 'full',
    },
    lifecycle_summary: { new: 1, active: 1, silent: 0, churn_risk: 0, never_ordered: 0 },
    distribution_summary: { distribution_rate: 0.5, terminal_base_count: 2 },
    modules: [],
    route_distribution: [],
    alerts: [],
  },
};
const productsEnv = {
  availability: { status: 'ready', missing_tables: [], missing_dimensions: [] },
  disclosure: {},
  data: {
    kpi: {
      active_sku_count: 1, a_count: 1, b_count: 0, c_count: 0, top3_concentration_pct: 100,
      overall_distribution_pct: 50, opportunity_store_count: 0, missing_cost_sku_count: 0,
    },
    sku_items: [{
      sku: 'SKU1', product_name: '饮料A', base_category: '饮料', abc_class: 'A',
      net_sales_cents: 100000, share_pct: 100, ordered_terminals: 2, distribution_pct: 50,
      recent_7d_daily_cents: 1000, period_daily_cents: 900,
      gross_profit_one_cents: 12345, gross_margin_one_pct: 25.5,
    }],
    category_summary: [{
      category: '饮料', sku_count: 1, net_sales_cents: 100000, share_pct: 100,
      ordered_terminals: 2, distribution_pct: 50,
      gross_profit_one_cents: 12345, gross_margin_one_pct: 25.5,
    }],
    product_quadrant: { items: [], x_median: 0, y_median: 0 },
  },
};
const weeklyEnv = {
  availability: { status: 'ready', missing_tables: [], missing_dimensions: [] },
  disclosure: {},
  data: {
    latest_week_kpi: {
      week_label: 'W1', days_in_week: 7, net_sales_cents: 100000,
      daily_avg_net_sales_cents: 14000, qoq_daily_avg_pct: null, store_count: 1, order_count: 1,
    },
    weeks: [{
      week_label: 'W1', week_start: '2026-10-01', week_end: '2026-10-07', days_in_week: 7,
      is_partial_week: false, gross_sales_cents: 100000, returns_cents: 0,
      net_sales_cents: 100000, daily_avg_net_sales_cents: 14000, return_rate_pct: 0,
      order_count: 1, store_count: 1,
      gross_profit_one_cents: 22222, gross_margin_one_pct: 22.2,
    }],
    period_net_sales_cents: 100000,
    dimension_week_matrix: [],
    sku_week_matrix: [],
  },
};
function effRep(name, openPct, retPct) {
  return {
    rep_name: name, rep_user_id: 'id-' + name, managed_terminals: 10,
    ordered_terminals: openPct == null ? 0 : Math.round(openPct / 10),
    terminal_open_rate_pct: openPct, return_rate_pct: retPct,
    new_stores: 0, active_stores: 1, silent_stores: 0, churn_risk_stores: 0,
    net_sales_cents: 100000, order_count: 1, avg_order_value_cents: 100000,
    avg_store_output_cents: 50000, active_skus: 1,
    gross_profit_one_cents: 33333, gross_margin_one_pct: 33.3, verified_fact_count: 0,
  };
}
const efficiencyEnv = {
  availability: { status: 'ready', missing_tables: [], missing_dimensions: [] },
  disclosure: {},
  data: {
    scope: 'team',
    team_kpi: {
      active_rep_count: 4, team_net_sales_cents: 400000, team_gross_sales_cents: 400000,
      valid_order_count: 4, active_store_count: 4, avg_net_sales_per_rep_cents: 100000,
      avg_orders_per_rep: 1, avg_terminals_per_rep: 10, team_terminal_open_rate_pct: 50,
      avg_store_output_cents: 50000, shared_terminal_count: 4,
      team_gross_profit_one_cents: 133332, avg_gross_profit_one_per_rep_cents: 33333,
      missing_cost_rows: 0, avg_new_stores_per_rep: 1,
    },
    rep_rows: [
      effRep('甲', null, 2),
      effRep('乙', 0, 0),
      effRep('丙', 85, 2),
      effRep('丁', 80, null),
    ],
    ranking: [{ rep_name: '丙', net_sales_cents: 100000 }],
    quadrant: { items: [], x_median: 0, y_median: 0 },
    weekly_matrix: [
      { name: '甲', values_cents: [100], total_cents: 100, consecutive_drop_weeks: 0 },
      { name: '乙', values_cents: [100], total_cents: 100, consecutive_drop_weeks: 0 },
      { name: '丙', values_cents: [100], total_cents: 100, consecutive_drop_weeks: 0 },
      { name: '丁', values_cents: [100], total_cents: 100, consecutive_drop_weeks: 0 },
    ],
    week_labels: ['W1'],
  },
};
const procurementEnv = {
  availability: { status: 'ready', missing_tables: [], missing_dimensions: [] },
  disclosure: {},
  data: {
    blocks: { stock_ready: true, po_ready: true },
    kpi: {
      cost_visible: true, stockout_risk: 0, overstock_risk: 0, near_expiry: 0, healthy: 1,
      pending_available: 0, expired_dead_stock_lots: 0, po_count: 1, supplier_count: 1,
      total_po_amount_cents: 55500, inventory_value_cents: 77700, missing_cost_skus: 0,
      stock_chart_uses_qty: false,
    },
    stock_items: [{
      warehouse_name: '主仓', sku: 'SKU1', product_name: '饮料A', available: 10,
      daily_avg_base_qty: 1, days_of_supply: 10, stock_status: 'healthy', expiry_status: '',
    }],
    purchase_orders: [{
      doc_no: 'PO1', detail_url: '', business_date: '2026-10-01', supplier_name: '供应商',
      line_count: 1, total_base_qty: 2, amount_cents: 55500,
      min_unit_price_cents: 100, max_unit_price_cents: 200,
    }],
    expired_dead_stock: { lot_count: 0, sku_count: 0, total_qty: 0, items: [] },
    warehouse_distribution: [],
    sku_chart: [],
  },
};
const alertsEnv = { summary: {}, categories: [], active_alerts: [], handled_alerts: [] };
"""


def test_wo54_w8_01_enterprise_boot_with_demo_query_is_not_demo() -> None:
    fetch_body = _BOOT_BASE + r"""
if (rec.path === '/api/workbench/bootstrap') return bootFixture(false, 'demo-lookalike-owner');
if (rec.path === '/api/workbench/overview') return overviewEnv;
if (rec.path === '/api/workbench/alerts') return alertsEnv;
if (rec.path === '/api/v2/today-actions') return { items: [] };
return {};
"""
    scenario = r"""
for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
await flush();
if (!requests.length || !requests[0].url.includes('/api/workbench/bootstrap')) {
  throw new Error('bootstrap was not first request: ' + JSON.stringify(requests.map((r) => r.url)));
}
if (!requests[0].url.includes('demo=1')) {
  throw new Error('unknown-mode bootstrap should still use query demo=1: ' + requests[0].url);
}
for (let i = 1; i < requests.length; i++) {
  if (requests[i].url.includes('demo=1')) {
    throw new Error('enterprise boot must stop appending demo=1: ' + requests[i].url);
  }
  if (requests[i].search.has('demo_role_focus')) {
    throw new Error('enterprise boot must not send demo_role_focus: ' + requests[i].url);
  }
}
if (!els['sb-demo-role-wrap'].classList.contains('hidden')) {
  throw new Error('demo role selector must be hidden for enterprise account');
}
if (els['hd-identity'].textContent.includes('脱敏演示')) {
  throw new Error('enterprise account was mislabeled as demo: ' + els['hd-identity'].textContent);
}
console.log('W8_01_ENTERPRISE_OK');
"""
    out = _run_app_script(fetch_body, scenario, search="?demo=1")
    assert "W8_01_ENTERPRISE_OK" in out


def test_wo54_w8_02_w8_03_demo_role_switch_clears_reloads_and_hides_costs() -> None:
    fetch_body = _BOOT_BASE + r"""
if (rec.path === '/api/workbench/bootstrap') return bootFixture(true, 'u-demo');
if (rec.path === '/api/workbench/overview') return overviewEnv;
if (rec.path === '/api/workbench/products') return productsEnv;
if (rec.path === '/api/workbench/efficiency') return efficiencyEnv;
if (rec.path === '/api/workbench/weekly') return weeklyEnv;
if (rec.path === '/api/workbench/procurement') return procurementEnv;
if (rec.path === '/api/workbench/alerts') return alertsEnv;
if (rec.path === '/api/v2/today-actions') return { items: [] };
return {};
"""
    scenario = r"""
for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
await flush();
const firstOverview = lastReq('/api/workbench/overview');
if (!firstOverview || firstOverview.search.get('demo_role_focus') !== 'boss' || !firstOverview.url.includes('demo=1')) {
  throw new Error('demo overview request params wrong: ' + (firstOverview && firstOverview.url));
}
function navClick(tabId) {
  const btn = navButtons[tabId];
  if (!btn || !btn.listeners.click || !btn.listeners.click.length) {
    throw new Error('missing nav button for ' + tabId);
  }
  btn.listeners.click[0]();
}
function checkNoFinance(html, where) {
  if (html.includes('毛利一') || html.includes('毛利率')) {
    throw new Error(where + ' leaked gross profit columns/values');
  }
  if (html.includes('¥123.45') || html.includes('¥222.22') || html.includes('¥333.33')) {
    throw new Error(where + ' leaked finance numeric values');
  }
}

// 老板岗位基线：商品页应有毛利列
navClick('products');
await flush();
if (!els['ck-main'].innerHTML.includes('毛利一') || !els['ck-main'].innerHTML.includes('¥123.45')) {
  throw new Error('boss products view should show gross profit baseline');
}

// 切换岗位到 ops：必须销毁图表、关抽屉、重载当前 products 并隐藏全部成本/毛利
const disposeBefore = sandbox.__disposeCount || 0;
els['sb-role-select'].value = 'ops';
els['sb-role-select'].listeners.change[0]();
await flush();
if ((sandbox.__disposeCount || 0) <= disposeBefore) {
  throw new Error('role switch must call SMBCharts.disposeAll()');
}
if (!els['ck-drawer'].classList.contains('hidden')) {
  throw new Error('role switch must close transient drawer');
}
const opsProducts = lastReq('/api/workbench/products');
if (!opsProducts || opsProducts.search.get('demo_role_focus') !== 'ops') {
  throw new Error('role switch must reload current tab with demo_role_focus=ops: ' + (opsProducts && opsProducts.url));
}
checkNoFinance(els['ck-main'].innerHTML, 'ops products');

// 人效页：财务列隐藏 + repPaceHtml 三态（NULL != 0）
navClick('efficiency');
await flush();
const effHtml = els['ck-main'].innerHTML;
checkNoFinance(effHtml, 'ops efficiency');
function sliceRep(html, name) {
  const marker = '<div class="ef-side-top"><b>' + name + '</b>';
  const idx = html.indexOf(marker);
  if (idx < 0) throw new Error('rep pace missing for ' + name);
  const rest = html.slice(idx);
  const next = rest.indexOf('ef-side-item', marker.length);
  return next > 0 ? rest.slice(0, next) : rest;
}
const repA = sliceRep(effHtml, '甲');
if (!repA.includes('数据待核') || repA.includes('节奏稳健') || repA.includes('开单率偏低')) {
  throw new Error('null open rate must show neutral 数据待核: ' + repA);
}
if (!repA.includes('width:0.0%;background:#94a3b8') || !repA.includes('待核')) {
  throw new Error('null open rate bar must be 0% gray and text 待核: ' + repA);
}
const repB = sliceRep(effHtml, '乙');
if (!repB.includes('0.00%') || !repB.includes('开单率偏低') || repB.includes('数据待核')) {
  throw new Error('explicit zero open rate must stay 0.00% and participate: ' + repB);
}
const repC = sliceRep(effHtml, '丙');
if (!repC.includes('节奏稳健') || repC.includes('数据待核')) {
  throw new Error('healthy rep must show 节奏稳健: ' + repC);
}
const repD = sliceRep(effHtml, '丁');
if (!repD.includes('数据待核') || repD.includes('节奏稳健') || repD.includes('开单率偏低')) {
  throw new Error('null return rate must block 节奏稳健/开单率偏低: ' + repD);
}

// 周度页：非财务演示岗位隐藏毛利列
navClick('weekly');
await flush();
checkNoFinance(els['ck-main'].innerHTML, 'ops weekly');

// 采购页：ops 无采购成本权，库存估值/采购成本/进价全部隐藏
navClick('procurement');
await flush();
const opsProc = els['ck-main'].innerHTML;
if (!opsProc.includes('已脱敏')) throw new Error('ops procurement should show 已脱敏 placeholder');
for (const bad of ['订单金额', '进价区间', '期间采购金额', '¥777.00', '¥555.00']) {
  if (opsProc.includes(bad)) throw new Error('ops procurement leaked cost: ' + bad);
}

// scm 有采购成本权：切到 scm 后重载采购并显示成本列
els['sb-role-select'].value = 'scm';
els['sb-role-select'].listeners.change[0]();
await flush();
const scmProcReq = lastReq('/api/workbench/procurement');
if (!scmProcReq || scmProcReq.search.get('demo_role_focus') !== 'scm') {
  throw new Error('scm role switch must reload procurement with demo_role_focus=scm');
}
const scmProc = els['ck-main'].innerHTML;
if (!scmProc.includes('订单金额') || !scmProc.includes('进价区间') || !scmProc.includes('¥555.00')) {
  throw new Error('scm procurement should keep cost visibility');
}
if (scmProc.includes('已脱敏')) {
  throw new Error('scm procurement should not show 已脱敏');
}
console.log('W8_02_W8_03_OK');
"""
    out = _run_app_script(fetch_body, scenario)
    assert "W8_02_W8_03_OK" in out


def test_wo54_w8_04_rebate_chart_preserves_null_and_tooltip_semantics() -> None:
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const start = src.indexOf('function drawRebateChart(');
const end = src.indexOf('\n  function renderShadowAcceptance', start);
if (start < 0 || end < 0) throw new Error('drawRebateChart not found');
const fnSrc = src.slice(start, end);
let captured = null;
let disposed = false;
const sandbox = {
  escHtml: (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;'),
  mountChart(_key, _domId, opt) { captured = opt; },
  disposeChart() { disposed = true; },
};
sandbox.__out = null;
vm.createContext(sandbox);
vm.runInContext(fnSrc + '; this.__out = drawRebateChart;', sandbox);
const draw = sandbox.__out;
draw({
  ranked_results: [
    { brand: '停用品牌', status: 'stopped', rebate_per_10k_capital: null, anti_stuffing_cap_breached: false },
    { brand: '可执行品牌', status: 'actionable', rebate_per_10k_capital: '2200.00', anti_stuffing_cap_breached: false },
  ],
});
if (!captured) throw new Error('chart option not mounted');
const data = captured.series[0].data;
if (data.length !== 2) throw new Error('data length wrong');
// reversed: index 0 = 可执行品牌, index 1 = 停用品牌
if (data[0].value !== 2200 || data[1].value !== null) {
  throw new Error('null rebate value must stay null, not 0: ' + JSON.stringify(data));
}
const fmt = captured.tooltip.formatter;
const tipNull = fmt([{ name: '停用品牌', data: data[1] }]);
if (!tipNull.includes('—（不适用/停用）')) throw new Error('null tooltip wrong: ' + tipNull);
if (tipNull.includes('：0') || tipNull.includes('0 元')) throw new Error('null tooltip leaked zero: ' + tipNull);
const tipOk = fmt([{ name: '可执行品牌', data: data[0] }]);
if (!tipOk.includes('2200.00 元/万元资金')) throw new Error('non-null tooltip unit wrong: ' + tipOk);
// richText 为纯文本渲染（由 mountChart 强制 renderMode:"richText" 防 XSS），不得对 A&B 二次实体转义
const tipAmp = fmt([{ name: 'A&B饮品', data: data[0] }]);
if (!tipAmp.includes('A&B饮品') || tipAmp.includes('&amp;')) {
  throw new Error('richText tooltip double-escaped ampersand: ' + tipAmp);
}
if (!src.includes('renderMode: "richText"')) {
  throw new Error('mountChart must enforce richText tooltip renderMode');
}
draw({ ranked_results: [] });
if (!disposed) throw new Error('empty list should dispose chart');
console.log('W8_04_OK');
"""
    out = _run_node(script, STATIC / "v2" / "v2_app.js")
    assert "W8_04_OK" in out


def test_wo54_w8_05_overview_alert_radar_generation_guard() -> None:
    fetch_body = _BOOT_BASE + r"""
if (rec.path === '/api/workbench/bootstrap') return bootFixture(true, 'demo-user');
if (rec.path === '/api/workbench/overview') return overviewEnv;
if (rec.path === '/api/workbench/products') return productsEnv;
if (rec.path === '/api/workbench/alerts') {
  return new Promise((resolve) => {
    T.resolveAlerts = () => resolve({
      summary: { active_count: 99 },
      categories: [],
      active_alerts: [{
        id: 'stale-1', category: 'churn', category_label: '假流失', severity: 'critical',
        title: 'STALE_ALERT_SHOULD_NOT_APPEAR', detail: 'stale', impact_cents: 123,
      }],
      handled_alerts: [],
    });
  });
}
if (rec.path === '/api/v2/today-actions') return { items: [] };
return {};
"""
    scenario = r"""
for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
await flush();
if (typeof T.resolveAlerts !== 'function') throw new Error('alerts fetch was not started');
// 切到 products，使 overview 侧载请求代际失效
navButtons['products'].listeners.click[0]();
await flush();
if (!els['ck-main'].innerHTML.includes('OVERVIEW_MARKER') && !els['ck-main'].innerHTML.includes('商品')) {
  // products 页面已渲染（至少不是错误页）
}
const productsHtml = els['ck-main'].innerHTML;
if (!productsHtml.includes('饮料A')) throw new Error('products view did not render');
sandbox.document.getElementById('ov-alert-radar-slot');
sandbox.document.getElementById('ov-brief-text');
const slotHtmlBefore = els['ov-alert-radar-slot'].innerHTML;
const briefBefore = els['ov-brief-text'].innerHTML;
T.resolveAlerts();
await flush(20);
if (els['ck-main'].innerHTML !== productsHtml) {
  throw new Error('stale alerts response overwrote active view');
}
if (els['ov-alert-radar-slot'].innerHTML !== slotHtmlBefore) {
  throw new Error('stale alerts response wrote ov-alert-radar-slot');
}
if (els['ov-brief-text'].innerHTML !== briefBefore) {
  throw new Error('stale alerts response wrote ov-brief-text');
}
console.log('W8_05_OK');
"""
    out = _run_app_script(fetch_body, scenario)
    assert "W8_05_OK" in out

    app_src = _src(COCKPIT / "app.js")
    assert "let overviewAlertSeq = 0;" in app_src
    assert app_src.count("overviewAlertSeq += 1;") >= 2
    assert "const mySeq = ++overviewAlertSeq;" in app_src
    assert "if (mySeq !== overviewAlertSeq || state.activeTab !== \"overview\") return;" in app_src


def test_wo54_w8_06_radar_list_generation_guard_and_loaded_list_type() -> None:
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const elems = {};
function makeEl(tag, cls, text) {
  return {
    tagName: String(tag || 'div').toUpperCase(),
    className: cls || '',
    textContent: text == null ? '' : String(text),
    value: '',
    href: '',
    download: '',
    children: [],
    listeners: {},
    style: {},
    attrs: {},
    classList: { add() {}, remove() {}, toggle() {} },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] || ''; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    appendChild(c) { this.children.push(c); return c; },
    replaceChildren(...a) { this.children = a.slice(); },
    click() { sandbox.clickedDownload = this.download; },
  };
}
const ids = [
  'radar-search', 'radar-list-host', 'radar-modal', 'radar-modal-title', 'radar-modal-body',
  'btn-modal-close', 'btn-radar-refresh', 'btn-radar-bleed', 'btn-radar-activate',
  'btn-radar-export', 'radar-mode-pill', 'radar-disclosure-text', 'kpi-funnel',
  'kpi-gap', 'kpi-restock', 'kpi-churn',
];
ids.forEach((id) => { elems[id] = makeEl(id, '', ''); });
const tabChurn = makeEl('button', 'r-tab', '');
tabChurn.getAttribute = (k) => (k === 'data-list' ? 'churn_alert' : '');
const tabRestock = makeEl('button', 'r-tab', '');
tabRestock.getAttribute = (k) => (k === 'data-list' ? 'restock_due' : '');
let domReadyCb = null;
const document = {
  getElementById: (id) => elems[id] || (elems[id] = makeEl(id, '', '')),
  querySelectorAll: (sel) => (sel === '.r-tab' ? [tabChurn, tabRestock] : []),
  createElement: (tag) => makeEl(tag, '', ''),
  createDocumentFragment: () => makeEl('frag', '', ''),
  addEventListener: (ev, fn) => { if (ev === 'DOMContentLoaded') domReadyCb = fn; },
};
const T = {};
let redirectUrl = null;
let blobTexts = [];
let dismissPayload = null;
let clickedDownload = null;
const fetchImpl = async (url, opts) => {
  const u = String(url);
  if (u.includes('/summary')) {
    return { status: 200, ok: true, json: async () => ({
      is_demo: false,
      run_mode: 'erp_cloud',
      funnel: {}, list_counts: {}, capabilities: { can_manage_radar: true, can_dismiss: true },
    }) };
  }
  if (u.includes('/lists/churn_alert')) {
    return new Promise((resolve) => {
      T.resolveChurn = () => resolve({
        status: 200, ok: true, json: async () => ({
          list_type: 'churn_alert',
          items: [{ entity_key: 'STALE_CHURN', action_tier: 'strong_evidence', payload: { store_name: '过期清单店', product_name: '旧品', reason_text: 'stale' } }],
        }),
      });
    });
  }
  if (u.includes('/lists/restock_due')) {
    return { status: 200, ok: true, json: async () => ({
      list_type: 'restock_due',
      items: [{ entity_key: 'RESTOCK_1', action_tier: 'strong_evidence', payload: { store_name: '补货店', product_name: '雪碧', reason_text: 'restock' } }],
    }) };
  }
  if (u.includes('/dismiss')) {
    dismissPayload = JSON.parse((opts && opts.body) || '{}');
    return { status: 200, ok: true, json: async () => ({ ok: true, dismissal_id: 1 }) };
  }
  return { status: 200, ok: true, json: async () => ({}) };
};
const sandbox = {
  window: { location: { search: '', pathname: '/radar', replace(u) { redirectUrl = u; } } },
  document,
  URLSearchParams,
  URL: { createObjectURL: () => 'blob:test', revokeObjectURL() {} },
  Blob: class { constructor(parts) { blobTexts.push(parts.join('')); } },
  setTimeout: (fn) => { T.timeout = fn; },
  fetch: (url, opts) => fetchImpl(url, opts),
  console,
  encodeURIComponent,
  alert: (m) => { T.lastAlert = m; },
  clickedDownload,
};
const tick = async (n) => {
  for (let i = 0; i < (n || 10); i++) await Promise.resolve();
  if (T.timeout) { const fn = T.timeout; T.timeout = null; fn(); }
};
function walk(node, pred, out = []) {
  if (!node) return out;
  if (pred(node)) out.push(node);
  for (const c of (node.children || [])) walk(c, pred, out);
  return out;
}
(async () => {
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox);
  domReadyCb();
  await tick();
  if (typeof T.resolveChurn !== 'function') throw new Error('churn list request not started');
  // 切换清单，使旧 churn 响应过期
  (tabRestock.listeners.click || []).forEach((fn) => fn());
  await tick();
  const host = elems['radar-list-host'];
  if (!JSON.stringify(host.children).includes('补货店')) {
    throw new Error('restock list did not render');
  }
  T.resolveChurn();
  await tick(15);
  const hostAfter = JSON.stringify(host.children);
  if (hostAfter.includes('过期清单店')) throw new Error('stale churn response overwrote active list');
  if (!hostAfter.includes('补货店')) throw new Error('active restock list was lost');

  // 导出必须绑定已验证 restock_due，且不包含过期 churn 数据
  (elems['btn-radar-export'].listeners.click || []).forEach((fn) => fn());
  if (!blobTexts[0] || !blobTexts[0].includes('补货店') || blobTexts[0].includes('过期清单店')) {
    throw new Error('CSV export mixed stale list: ' + blobTexts[0]);
  }
  if (sandbox.clickedDownload !== 'shangmao_radar_restock_due.csv') {
    throw new Error('CSV filename did not bind loadedListType: ' + sandbox.clickedDownload);
  }
  // dismiss 必须使用已验证 loadedListType=restock_due
  const dismissBtns = walk(host, (n) => n.tagName === 'BUTTON' && n.textContent === '以后不看');
  if (!dismissBtns.length) throw new Error('dismiss button missing');
  await dismissBtns[0].listeners.click[0]();
  await tick();
  if (!dismissPayload || dismissPayload.list_type !== 'restock_due') {
    throw new Error('dismiss used wrong list_type: ' + JSON.stringify(dismissPayload));
  }
  console.log('W8_06_OK');
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });
"""
    out = _run_node(script, STATIC / "radar" / "radar.js")
    assert "W8_06_OK" in out
    radar_src = _src(STATIC / "radar" / "radar.js")
    assert "let listReqSeq = 0;" in radar_src
    assert "state.loadedListType = respListType;" in radar_src
    assert "mySeq !== listReqSeq || state.activeList !== listType" in radar_src


def test_wo54_w8_07_ai_advisor_confirmed_cloud_generation_guard() -> None:
    script = r"""
const fs = require('fs');
const vm = require('vm');
const advSrc = fs.readFileSync(process.argv[1], 'utf8');
const nodes = [];
const posted = [];
const getCalls = [];
let postStep = 0;
let resolveConfirmPost = null;
function mk(tag) {
  const n = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    type: '',
    title: '',
    disabled: false,
    checked: false,
    style: {},
    children: [],
    attributes: {},
    listeners: {},
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      toggle(c, f) { if (f) this._s.add(c); else this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); },
    replaceChildren(...a) { this.children = []; a.forEach((x) => this.appendChild(x)); },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] || null; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    click() { (this.listeners.click || []).forEach((fn) => fn({ target: this })); },
    focus() {},
  };
  nodes.push(n);
  return n;
}
const body = mk('body');
const sandbox = {
  URLSearchParams,
  Promise,
  setTimeout: () => 0,
  clearTimeout() {},
  Date,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  JSON,
  Set,
  console,
  window: null,
  SMBAPI: {
    get: async (p) => {
      getCalls.push(p);
      if (p === '/api/workbench/advisor/cloud/status') {
        return {
          activated: true,
          cloud_enabled: true,
          can_manage: true,
          byok_enabled: false,
          tariffs: { standard: 15, expert: 50 },
          billing_policy: { standard: 15, expert: 50, economy: 5, per_user_daily_auto_standard_cap: 60, config_version: 3 },
          wallet: { balance_credits: 1880, tariff: { standard: 15, expert: 50 } },
        };
      }
      return {};
    },
    post: async (p, payload) => {
      posted.push({ path: p, payload });
      postStep += 1;
      if (postStep === 1) {
        return {
          intent: 'overview', intent_label: '经营总览', engine_mode: 'deterministic',
          role: 'boss', role_label: '老板全局', reply: '本机账本结论', metrics: [], bullets: [],
          cloud_cta: {
            kind: 'confirm_cloud_diagnosis',
            message: '是否请专家深度诊断？',
            confirm_message_id: 'msg_1',
            expected_config_version: 3,
            tariffs: { standard: 15, expert: 50, economy: 5 },
            expert_confirm_token: 'tok_exp',
            standard_confirm_token: 'tok_std',
            original_message: '老店为什么不拿货了怎么破局',
          },
        };
      }
      return new Promise((resolve) => { resolveConfirmPost = resolve; });
    },
  },
  document: {
    readyState: 'complete',
    documentElement: { getAttribute: () => 'light' },
    body,
    createElement: mk,
    getElementById: (id) => nodes.find((n) => n.id === id) || null,
    querySelectorAll: () => [],
    addEventListener() {},
  },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(advSrc, sandbox);
sandbox.SMBAIAdvisor.init({ getRole: () => 'boss', isDemo: () => false, getFilters: () => ({}) });
sandbox.SMBAIAdvisor.open();
const flush = async (n) => { for (let i = 0; i < (n || 5); i++) await Promise.resolve(); };
(async () => {
  await flush();
  await sandbox.SMBAIAdvisor.ask('老店为什么不拿货了怎么破局', '');
  await flush();
  const stdBtn = nodes.find((n) => n.attributes['data-confirm-tier'] === 'standard');
  if (!stdBtn) throw new Error('standard confirm button missing');
  stdBtn.click();
  await flush();
  if (posted.length !== 2) throw new Error('confirmed cloud request not sent: ' + posted.length);
  if (typeof resolveConfirmPost !== 'function') throw new Error('confirm post not pending');
  // 在途点击「新对话」，使旧请求代际失效
  const resetBtn = nodes.find((n) => n.id === 'zk-advisor-reset');
  if (!resetBtn) throw new Error('new conversation button missing');
  resetBtn.click();
  await flush();
  resolveConfirmPost({
    intent: 'overview', query_scope: { period_start: '2026-10-01' }, engine_mode: 'cloud_expert_pending',
    cloud_job_token: 'stale-job-token', cloud_poll_after_ms: 1000, reply: 'STALE_CLOUD_REPLY_SHOULD_NOT_APPEAR',
  });
  await flush(20);
  const hasStale = nodes.some((n) => n.textContent && n.textContent.includes('STALE_CLOUD_REPLY_SHOULD_NOT_APPEAR'));
  if (hasStale) throw new Error('stale confirmed cloud response inserted old bubble');
  const hasPoll = getCalls.some((p) => String(p).includes('/cloud/jobs/'));
  if (hasPoll) throw new Error('stale confirmed cloud response started old polling: ' + JSON.stringify(getCalls));
  const hasError = nodes.some((n) => n.textContent && n.textContent.includes('查询遇到问题'));
  if (hasError) throw new Error('stale confirmed cloud path rendered error bubble');
  console.log('W8_07_OK');
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });
"""
    out = _run_node(script, COCKPIT / "ai_advisor.js")
    assert "W8_07_OK" in out
    ai_src = _src(COCKPIT / "ai_advisor.js")
    confirm_start = ai_src.index("async function sendConfirmedCloudDiagnosis")
    confirm_end = ai_src.index("async function sendQuestion", confirm_start)
    confirm_src = ai_src[confirm_start:confirm_end]
    assert "const myReqSeq = ++activeReqSeq;" in confirm_src
    assert confirm_src.count("myReqSeq !== activeReqSeq") >= 2
    assert "if (myReqSeq === activeReqSeq)" in confirm_src


def test_wo54_w8_08_v2_load_today_generation_guard() -> None:
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const start = src.indexOf('let todayReqSeq = 0;');
const end = src.indexOf('\n  function verifyCloseFormHtml', start);
if (start < 0 || end < 0) throw new Error('loadToday block not found');
const snippet = src.slice(start, end);
const pending = [];
const body = { className: '', textContent: '', innerHTML: '' };
const state = { todayAsOf: null };
const sandbox = {
  Promise,
  Number,
  String,
  $: () => body,
  escHtml: (s) => String(s == null ? '' : s),
  errMsg: (e) => (e && e.message ? e.message : String(e)),
  redirectToLoginIfUnauth: () => false,
  renderToday: (rep) => {
    state.todayAsOf = rep.as_of_date;
    return 'RENDER:' + rep.marker;
  },
  mount: (el, content) => {
    el.innerHTML = typeof content === 'string' ? content : (content && content.textContent) || '';
  },
  missBox: (title, text) => ({ textContent: title + ':' + (text || '') }),
  get: (_path, _params) => new Promise((resolve, reject) => pending.push({ resolve, reject })),
  state,
  __out: null,
};
sandbox.document = { getElementById: () => body };
vm.createContext(sandbox);
vm.runInContext(snippet + '; this.__out = loadToday;', sandbox);
const loadToday = sandbox.__out;
const tick = async () => { await Promise.resolve(); await Promise.resolve(); };
(async () => {
  const p1 = loadToday();
  const p2 = loadToday();
  if (pending.length !== 2) throw new Error('expected 2 pending requests');
  pending[1].resolve({ marker: 'SECOND', as_of_date: '2026-02' });
  await p2;
  await tick();
  if (body.innerHTML !== 'RENDER:SECOND' || state.todayAsOf !== '2026-02') {
    throw new Error('second response not rendered: ' + body.innerHTML);
  }
  pending[0].resolve({ marker: 'FIRST', as_of_date: '2026-01' });
  await p1;
  await tick();
  if (body.innerHTML !== 'RENDER:SECOND' || state.todayAsOf !== '2026-02') {
    throw new Error('stale resolve overwrote today view: ' + body.innerHTML + ' / ' + state.todayAsOf);
  }
  const p3 = loadToday();
  const p4 = loadToday();
  pending[3].resolve({ marker: 'FOURTH', as_of_date: '2026-04' });
  await p4;
  await tick();
  pending[2].reject(new Error('STALE_ERROR'));
  await p3;
  await tick();
  if (body.innerHTML !== 'RENDER:FOURTH' || state.todayAsOf !== '2026-04' || body.innerHTML.includes('读取受限')) {
    throw new Error('stale rejection overwrote today view: ' + body.innerHTML + ' / ' + state.todayAsOf);
  }
  console.log('W8_08_OK');
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });
"""
    out = _run_node(script, STATIC / "v2" / "v2_app.js")
    assert "W8_08_OK" in out
    v2_src = _src(STATIC / "v2" / "v2_app.js")
    for token in (
        "let todayReqSeq = 0;",
        "if (mySeq !== todayReqSeq) return;",
        "let waterfallReqSeq = 0;",
        "if (mySeq !== waterfallReqSeq) return;",
        "let healthReqSeq = 0;",
        "if (mySeq !== healthReqSeq) return;",
        "let sandboxReqSeq = 0;",
        "if (mySeq !== sandboxReqSeq) return;",
    ):
        assert token in v2_src, f"missing loader guard token: {token}"


def test_wo54_w8_09_mobile_more_order_includes_target_profit() -> None:
    mobile_app_src = _src(COCKPIT / "mobile" / "mobile_app.js")
    mobile_views_src = _src(COCKPIT / "mobile" / "mobile_views.js")
    more_subviews_match = re.search(r"const MORE_SUBVIEWS = new Set\(\[(.*?)\]\);", mobile_app_src, re.S)
    more_order_match = re.search(r"const moreOrder = \[(.*?)\];", mobile_views_src)
    assert more_subviews_match
    assert more_order_match
    subviews = re.findall(r'"([^"]+)"', more_subviews_match.group(1))
    order = re.findall(r'"([^"]+)"', more_order_match.group(1))
    assert "target-profit" in order
    assert order == subviews, f"mobile moreOrder must match MORE_SUBVIEWS: {order} != {subviews}"

    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
function makeNode(tag, cls, text) {
  const n = {
    tagName: String(tag || 'div').toUpperCase(),
    className: cls || '',
    textContent: text == null ? '' : String(text),
    dataset: {},
    children: [],
    listeners: {},
    style: {},
    setAttribute() {},
    addEventListener(ev, fn) { (n.listeners[ev] = n.listeners[ev] || []).push(fn); },
    appendChild(c) { n.children.push(c); return c; },
    replaceChildren(...a) { n.children = a.slice(); },
  };
  return n;
}
const goTabs = [];
const UI = {
  TAB_ICONS: {},
  BIZ_TAB_DESCS: { 'target-profit': '目标与毛利说明' },
  ROLE_LABELS: { boss: '老板' },
  makeSecTitle: () => makeNode('div', 'sec'),
  el: (tag, cls, text) => makeNode(tag, cls, text),
  makeIcon: () => makeNode('span'),
  makePill: (text, cls) => makeNode('span', cls, text),
  bizTabTitle: (t) => t.title || t.id,
  openLockedTabGuide: () => {},
  makeCard: () => ({ card: makeNode('div'), body: makeNode('div') }),
};
const sandbox = {
  window: null,
  document: {
    createDocumentFragment: () => makeNode('frag'),
    createElement: (tag) => makeNode(tag),
  },
  SMBMobileUI: UI,
  SMBMobileCharts: {},
  SMBAPI: { withDemo: (p) => p, buildSwitchUrl: (p) => p },
  sessionStorage: { setItem() {} },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(src, sandbox);
const tabs = ['target-profit', 'weekly', 'efficiency', 'finance', 'procurement', 'fulfillment', 'expenses-roi', 'data-ontology']
  .map((id) => ({ id, title: id, status: 'ready', badge_count: 0 }));
const container = makeNode('div');
sandbox.SMBMobileViews.renderMoreHub(container, {
  boot: { role: 'boss', tenant_source: '演示数据', user_id: 'u', is_demo: true, tabs },
  goTab: (id) => goTabs.push(id),
});
const frag = container.children[0];
const tiles = [];
(function walk(node) {
  if (!node) return;
  if (node.dataset && node.dataset.moreTab) tiles.push(node);
  (node.children || []).forEach(walk);
})(frag);
const ids = tiles.map((t) => t.dataset.moreTab);
if (JSON.stringify(ids) !== JSON.stringify(tabs.map((t) => t.id))) {
  throw new Error('more hub tile order wrong: ' + JSON.stringify(ids));
}
const tpTile = tiles.find((t) => t.dataset.moreTab === 'target-profit');
if (!tpTile) throw new Error('target-profit tile missing');
(tpTile.listeners.click || []).forEach((fn) => fn());
if (goTabs[0] !== 'target-profit') throw new Error('clicking target-profit tile did not navigate');
console.log('W8_09_OK');
"""
    out = _run_node(script, COCKPIT / "mobile" / "mobile_views.js")
    assert "W8_09_OK" in out


def test_p2_w2c_1_same_tab_overview_filter_race_blocks_stale_alerts() -> None:
    """W2C-P2-1：停留在总览页切换筛选触发两次并发 alerts 请求，旧响应晚到不得覆盖新响应。"""
    fetch_body = _BOOT_BASE + r"""
if (rec.path === '/api/workbench/bootstrap') return bootFixture(true, 'demo-user');
if (rec.path === '/api/workbench/overview') return overviewEnv;
if (rec.path === '/api/workbench/alerts') {
  T.alertResolvers = T.alertResolvers || [];
  const idx = T.alertResolvers.length;
  return new Promise((resolve) => {
    T.alertResolvers.push(() => resolve({
      summary: { active_count: idx === 0 ? 99 : 1 },
      categories: [],
      active_alerts: [{
        id: 'a-' + idx, category: 'churn', category_label: '假流失', severity: 'critical',
        title: idx === 0 ? 'STALE_FILTER_ALERT_0' : 'FRESH_FILTER_ALERT_1',
        detail: 'd', impact_cents: 100,
      }],
      handled_alerts: [],
    }));
  });
}
if (rec.path === '/api/v2/today-actions') return { items: [] };
return {};
"""
    scenario = r"""
for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
await flush();
if (!T.alertResolvers || T.alertResolvers.length < 1) throw new Error('first alerts fetch missing');
// 仍停留在 overview 页，触发同页二次刷新（模拟改筛选），此时 state.activeTab 仍为 overview
navButtons['overview'].listeners.click[0]();
await flush();
if (T.alertResolvers.length < 2) throw new Error('second alerts fetch missing');
// 先让新请求(1)返回，再让旧请求(0)晚到返回
T.alertResolvers[1]();
await flush(20);
const freshHtml = els['ov-alert-radar-slot'].innerHTML;
if (!freshHtml.includes('FRESH_FILTER_ALERT_1')) {
  throw new Error('fresh alerts did not render: ' + freshHtml);
}
T.alertResolvers[0]();
await flush(20);
const afterStaleHtml = els['ov-alert-radar-slot'].innerHTML;
if (afterStaleHtml.includes('STALE_FILTER_ALERT_0') || !afterStaleHtml.includes('FRESH_FILTER_ALERT_1')) {
  throw new Error('stale same-tab alerts overwrote fresh overview: ' + afterStaleHtml);
}
console.log('P2_W2C_RACE_OK');
"""
    out = _run_app_script(fetch_body, scenario)
    assert "P2_W2C_RACE_OK" in out


def test_p2_w2c_4_5_6_null_return_rate_color_v2_loaders_and_versioned_v2_radar_html() -> None:
    """W2C-P2-4/5/6：退货率 NULL 不显绿条；V2 全 loader 带代际守卫；/v2 与 /radar 注入 build_hash。"""
    from fastapi.testclient import TestClient

    from shangmao.api.app import create_app
    from shangmao.api.cockpit_assets import get_cockpit_build_hash

    # W2C-P2-4: app.js 与 mobile_views.js 在 return_rate_pct==null 时不走 p-g/"g"
    app_src = _src(COCKPIT / "app.js")
    mob_src = _src(COCKPIT / "mobile" / "mobile_views.js")
    assert 'k.return_rate_pct == null ? "o"' in app_src
    assert 'k.return_rate_pct == null ? "p-o"' in app_src
    assert 'k.return_rate_pct == null ? "o"' in mob_src

    # W2C-P2-5: v2_app.js 其余 loader 均带请求代际守卫
    v2_src = _src(STATIC / "v2" / "v2_app.js")
    for seq_var in (
        "configReqSeq",
        "voucherAuditReqSeq",
        "roiReqSeq",
        "inversionReqSeq",
        "rebateReqSeq",
        "shadowReqSeq",
    ):
        assert f"let {seq_var} = 0;" in v2_src
        assert f"if (mySeq !== {seq_var}) return;" in v2_src

    # W2C-P2-6: /v2 与 /radar HTML 注入 ?v=<build_hash> 且静态脚本返回 no-cache
    bh = get_cockpit_build_hash()
    cli = TestClient(create_app())
    r_v2 = cli.get("/v2?demo=1")
    r_rad = cli.get("/radar?demo=1")
    assert r_v2.status_code == 200
    assert r_rad.status_code == 200
    assert f'/static/v2/v2_app.js?v={bh}"' in r_v2.text
    assert f'/static/radar/radar.js?v={bh}"' in r_rad.text
    assert "no-store" in r_v2.headers.get("cache-control", "").lower()
    r_v2_js = cli.get(f"/static/v2/v2_app.js?v={bh}")
    r_rad_js = cli.get(f"/static/radar/radar.js?v={bh}")
    assert "no-cache" in r_v2_js.headers.get("cache-control", "").lower()
    assert "no-cache" in r_rad_js.headers.get("cache-control", "").lower()
