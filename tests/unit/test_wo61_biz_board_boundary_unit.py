"""WO-61 业务分析看板边界重构与门店绩效升级单元测试（静态守卫 + Node VM 沙箱）。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

# ruff: noqa: E501

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_COCKPIT = _REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"
_MOBILE = _COCKPIT / "mobile"
_SVG_NS = "http://www.w3.org/2000/svg"
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
_FORBIDDEN_DOM = (
    r"\.innerHTML\b",
    r"\.outerHTML\b",
    r"\binsertAdjacentHTML\b",
    r"\bsrcdoc\b",
    r"\beval\s*\(",
    r"\bnew\s+Function\s*\(",
    r"\bdocument\.write\s*\(",
)


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.fail("WO-61 前端沙箱测试要求本机安装 node")
    return node


def _run_node(script: str) -> dict[str, object]:
    proc = subprocess.run(
        # VM 脚本内嵌完整前端资源，使用标准输入避免 Linux 单参数长度限制。
        [_node(), "-"],
        input=script,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node VM 测试失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_pure_dom_zero_emoji_zero_cdn_guards() -> None:
    for rel in ("distill_insights.js", "mobile/mobile_ui.js", "mobile/mobile_views.js"):
        src = (_COCKPIT / rel).read_text(encoding="utf-8")
        for pat in _FORBIDDEN_DOM:
            assert not re.search(pat, src, flags=re.IGNORECASE), f"{rel} 违规匹配: {pat}"
        assert _EMOJI_RE.search(src) is None, f"{rel} 禁止使用系统 Emoji"
        cleaned = src.replace(_SVG_NS, "").replace('"http://localhost"', "")
        assert not re.search(r"https?://", cleaned), f"{rel} 存在外链"


def test_app_js_wo61_title_and_operations_boundary_in_node_vm() -> None:
    app_src = (_COCKPIT / "app.js").read_text(encoding="utf-8")
    assert '"distill-insights": "商圈与卖进"' in app_src
    assert 'data-goto="distill-insights"' in app_src
    assert "打开手机版「顺路三卡」看进店话术" in app_src
    assert "op-ful-chart" not in app_src
    assert "op-warn-tbody" not in app_src
    assert "沉默与流失预警门店清单" not in app_src
    assert "门店复购提醒清单" not in app_src

    # 在 Node VM 中执行 app.js 的内部 renderOperations / renderProducts（通过导出测试钩子）
    # 注入最小 DOM 与 charts/API 桩，不改动生产 app.js
    hook = r"""
globalThis.__WO61_HOOK = {
  BIZ_TAB_TITLES,
  state,
  filterOpsStores,
  renderOperations,
  renderProducts,
};
"""
    patched = app_src.replace("})(window);", hook + "\n})(window);")
    script = f"""
const vm = require('vm');
function noop() {{}}
function makeEl(id) {{
  return {{
    id: id || '',
    value: '',
    textContent: '',
    innerHTML: '',
    dataset: {{}},
    style: {{}},
    classList: {{ add: noop, remove: noop, toggle: noop, contains: () => false }},
    setAttribute: noop,
    getAttribute: () => '',
    appendChild: noop,
    addEventListener: noop,
    querySelectorAll: () => [],
    querySelector: () => null,
  }};
}}
const sandbox = {{
  window: null,
  document: {{
    documentElement: {{ setAttribute: noop, getAttribute: () => 'light' }},
    body: makeEl('body'),
    getElementById: (id) => makeEl(id),
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (tag) => makeEl(tag),
    addEventListener: noop,
  }},
  localStorage: {{ getItem: () => null, setItem: noop, removeItem: noop }},
  location: {{ search: '', pathname: '/cockpit', href: '/cockpit' }},
  history: {{ replaceState: noop }},
  URLSearchParams,
  console,
  setTimeout,
  clearTimeout,
  SMBCharts: {{
    fmtYuan: (v) => v == null ? '待核' : '¥' + (Number(v) / 100).toFixed(2),
    fmtWan: (v) => v == null ? '待核' : (Number(v) / 1000000).toFixed(2) + '万',
    fmtShortYuan: (v) => v == null ? '待核' : String(Math.round(Number(v) / 100)),
    disposeAll: noop,
    disposeInside: noop,
  }},
  SMBAPI: {{
    withDemo: (p) => p,
    get: async () => ({{}}),
  }},
}};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext({json.dumps(patched)}, sandbox);
const H = sandbox.__WO61_HOOK;

const finEnv = {{
  availability: {{ status: 'ready' }},
  data: {{
    kpi: {{
      total_terminals: 10,
      ordered_terminal_count: 6,
      terminal_order_rate_pct: 60.0,
      new_terminals: 1,
      active_terminals: 5,
      silent_terminals: 2,
      churn_risk_terminals: 1,
      single_sku_store_ratio_pct: 16.67,
      return_coverage_status: 'complete',
      terminal_gross_sales_cents: 52000,
      terminal_returns_cents: 2000,
      terminal_net_sales_cents: 50000,
      terminal_return_rate_pct: 3.85,
      terminal_order_count: 8,
      avg_store_output_cents: 8333,
      avg_order_value_cents: 6250,
      terminal_gp1_cents: 12000,
      terminal_gm1_pct: 24.0,
      terminal_missing_cost_rows: 1,
      overdue_ar_terminal_count: 1,
    }},
    lifecycle_summary: {{ new: 1, active: 5, silent: 2, churn_risk: 1, never_ordered: 1 }},
    store_quadrant: {{ items: [], median_population_count: 6, display_count: 0, omitted_count: 0 }},
    daily_heatmap: {{ cols: [], mode: 'dimension', rows: [] }},
    region_performance: {{
      mode: 'dimension',
      dim_key: 'route',
      rows: [{{
        region_name: '城东线',
        total_terminals: 6,
        ordered_terminals: 4,
        order_rate_pct: 66.67,
        order_count: 5,
        active_skus: 3,
        gross_sales_cents: 32000,
        returns_cents: 2000,
        net_sales_cents: 30000,
        share_pct: 60.0,
        return_rate_pct: 6.25,
        avg_store_output_cents: 7500,
        gross_profit_one_cents: 7000,
        gross_margin_one_pct: 23.33,
        missing_cost_rows: 0,
      }}],
    }},
    store_performance: {{
      total_count: 1,
      truncated: false,
      items: [{{
        customer_id: 1,
        store_name: '东线示范店',
        region_name: '城东线',
        quadrant: '核心高频店',
        gross_sales_cents: 32000,
        returns_cents: 2000,
        net_sales_cents: 30000,
        return_rate_pct: 6.25,
        order_count: 5,
        avg_order_value_cents: 6000,
        active_skus: 3,
        last_order_date: '2026-10-20',
        last_doc_no: 'SO-01',
        detail_url: '/api/workbench/detail-link?doc_ref=sales_order:SO-01',
        gross_profit_one_cents: 7000,
        gross_margin_one_pct: 23.33,
        missing_cost_rows: 1,
        has_overdue_ar: true,
      }}],
    }},
  }},
}};

const nonFinEnv = JSON.parse(JSON.stringify(finEnv));
delete nonFinEnv.data.kpi.terminal_gp1_cents;
delete nonFinEnv.data.kpi.terminal_gm1_pct;
delete nonFinEnv.data.kpi.terminal_missing_cost_rows;
delete nonFinEnv.data.kpi.overdue_ar_terminal_count;
nonFinEnv.data.region_performance.rows.forEach((r) => {{
  delete r.gross_profit_one_cents;
  delete r.gross_margin_one_pct;
  delete r.missing_cost_rows;
}});
nonFinEnv.data.store_performance.items.forEach((s) => {{
  delete s.gross_profit_one_cents;
  delete s.gross_margin_one_pct;
  delete s.missing_cost_rows;
  delete s.has_overdue_ar;
}});

H.state.boot = {{ role: 'boss', tabs: [{{ id: 'operations' }}, {{ id: 'distill-insights' }}] }};
H.state.demoRole = 'boss';
const bossHtml = H.renderOperations(finEnv);

H.state.boot = {{ role: 'finance', tabs: [{{ id: 'operations' }}, {{ id: 'distill-insights' }}] }};
H.state.demoRole = 'finance';
const finHtml = H.renderOperations(finEnv);

H.state.boot = {{ role: 'ops', tabs: [{{ id: 'operations' }}, {{ id: 'distill-insights' }}] }};
H.state.demoRole = 'ops';
const opsHtml = H.renderOperations(nonFinEnv);

H.state.boot = {{ role: 'scm', tabs: [{{ id: 'operations' }}, {{ id: 'distill-insights' }}] }};
H.state.demoRole = 'scm';
const scmHtml = H.renderOperations(nonFinEnv);

H.state.boot = {{ role: 'sales', tabs: [{{ id: 'operations' }}] }};
H.state.demoRole = 'sales';
const salesHtml = H.renderOperations(nonFinEnv);

// renderProducts 打通商圈与卖进
H.state.boot = {{ role: 'boss', tabs: [{{ id: 'products' }}, {{ id: 'distill-insights' }}] }};
H.state.demoRole = 'boss';
const prodHtml = H.renderProducts({{
  availability: {{ status: 'ready' }},
  data: {{
    kpi: {{ active_sku_count: 1, a_count: 1, b_count: 0, c_count: 0, top3_concentration_pct: 100, overall_distribution_pct: 50, opportunity_store_count: 1, return_coverage_status: 'complete' }},
    sku_items: [],
    opportunity_stores: [],
    sku_gap_opportunity_stores: [],
    category_summary: [],
    product_quadrant: {{ items: [] }},
  }},
}});

// 共管多节点筛选与共管重叠不计占比渲染核验
const multiStores = [
  {{ store_name: '共管甲店', region_name: '城东线 / 重点KA组', region_names: ['城东线', '重点KA组'], quadrant: '核心高频店' }},
  {{ store_name: '西线丙店', region_name: '城西线', region_names: ['城西线'], quadrant: '待激活店' }},
];
const hitEast = H.filterOpsStores(multiStores, '城东线', 'all', '').map((x) => x.store_name);
const hitKa = H.filterOpsStores(multiStores, '重点KA组', 'all', '').map((x) => x.store_name);

const overlapEnv = JSON.parse(JSON.stringify(finEnv));
overlapEnv.data.region_performance.has_multi_bind_overlap = true;
overlapEnv.data.region_performance.rows[0].share_pct = null;
H.state.boot = {{ role: 'boss', tabs: [{{ id: 'operations' }}, {{ id: 'distill-insights' }}] }};
H.state.demoRole = 'boss';
const overlapHtml = H.renderOperations(overlapEnv);

console.log(JSON.stringify({{
  distillTitle: H.BIZ_TAB_TITLES['distill-insights'],
  bossHtml,
  finHtml,
  opsHtml,
  scmHtml,
  salesHtml,
  prodHtml,
  hitEast,
  hitKa,
  overlapHtml,
}}));
"""
    res = _run_node(script)
    assert res["distillTitle"] == "商圈与卖进"

    for label in ("bossHtml", "finHtml"):
        html = str(res[label])
        assert "区域 / 线路绩效产出对比表" in html
        assert "门店绩效产出排行明细表" in html
        assert "已核毛利一" in html
        assert "毛利率" in html
        assert "有逾期欠款" in html
        assert "部分待核" in html
        assert 'data-goto="distill-insights"' in html
        assert "商圈与卖进" in html
        assert "仓配发货时效" not in html
        assert "沉默与流失预警门店清单" not in html
        assert "门店复购提醒清单" not in html

    for label in ("opsHtml", "scmHtml", "salesHtml"):
        html = str(res[label])
        assert "毛利" not in html, f"{label} 泄漏了「毛利」字样"
        assert "逾期欠款" not in html, f"{label} 泄漏了「逾期欠款」字样"
        assert "门店绩效产出排行明细表" in html

    assert "顺路三卡" in str(res["salesHtml"])
    assert 'data-goto="distill-insights"' not in str(res["salesHtml"])
    assert 'data-goto="distill-insights"' in str(res["prodHtml"])
    assert "去「商圈与卖进」精准扩品" in str(res["prodHtml"])
    assert res["hitEast"] == ["共管甲店"]
    assert res["hitKa"] == ["共管甲店"]
    assert "共管不计占比" in str(res["overlapHtml"])
    assert "含共管重叠" in str(res["overlapHtml"])


def test_distill_insights_js_renders_new_wo61_titles_pure_dom() -> None:
    ds_src = (_COCKPIT / "distill_insights.js").read_text(encoding="utf-8")
    script = f"""
const vm = require('vm');
class N {{
  constructor(t, ns) {{
    this.tagName = ns ? t : String(t).toUpperCase();
    this.childNodes = [];
    this.attrs = {{}};
    this.style = {{}};
    this.dataset = {{}};
    this.listeners = {{}};
    this._cls = new Set();
    this._text = '';
  }}
  get className() {{ return [...this._cls].join(' '); }}
  set className(v) {{ this._cls = new Set(String(v).split(/\\s+/).filter(Boolean)); }}
  get classList() {{
    const s = this;
    return {{ add: (...c) => c.forEach((x) => s._cls.add(x)), remove: (...c) => c.forEach((x) => s._cls.delete(x)), toggle: (x, f) => (f === undefined ? !s._cls.has(x) : f) ? s._cls.add(x) : s._cls.delete(x), contains: (x) => s._cls.has(x) }};
  }}
  set innerHTML(_v) {{ throw new Error('FORBIDDEN innerHTML'); }}
  get textContent() {{ return this._text + this.childNodes.map((c) => c.textContent).join(''); }}
  set textContent(v) {{ this.childNodes = []; this._text = String(v); }}
  get firstChild() {{ return this.childNodes[0] || null; }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  getAttribute(k) {{ return this.attrs[k] || ''; }}
  appendChild(c) {{ if (c) this.childNodes.push(c); return c; }}
  removeChild(c) {{ this.childNodes = this.childNodes.filter((x) => x !== c); return c; }}
  addEventListener(e, fn) {{ (this.listeners[e] = this.listeners[e] || []).push(fn); }}
}}
const sandbox = {{
  window: null,
  document: {{
    createElement: (t) => new N(t),
    createElementNS: (ns, t) => new N(t, ns),
    createDocumentFragment: () => new N('#FRAG'),
    body: new N('body'),
    addEventListener: () => {{}},
  }},
  console,
}};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext({json.dumps(ds_src)}, sandbox);
const host = new N('div');
sandbox.window.SMBDistillInsights.render(host, {{
  availability: {{ status: 'ready' }},
  data: {{
    availability: {{ status: 'ready' }},
    metric_basis: 'margin',
    quadrant: {{ points: [], summary: {{}}, axis_labels: {{ x: '同群铺市率', y: '账面净毛利率' }} }},
    triage: {{ rows: [] }},
    health_gate: {{ checks: [] }},
    anti_gaming: {{ reps: [] }},
  }},
}}, {{ role: 'boss' }});
const lockedHost = new N('div');
sandbox.window.SMBDistillInsights.render(lockedHost, {{
  availability: {{ status: 'locked' }},
  data: {{ availability: {{ status: 'locked', unlock_hint: '请导入基础表' }} }},
}}, {{ role: 'boss' }});
console.log(JSON.stringify({{ text: host.textContent, lockedText: lockedHost.textContent }}));
"""
    res = _run_node(script)
    text = str(res["text"])
    assert "可卖进主品选品池" in text
    assert "同商圈卖进缺口与真假停购分诊" in text
    assert "批发主品四象限" not in text
    assert "商圈与卖进" in str(res["lockedText"])


def test_mobile_views_operations_pure_dom_and_visit_cards_cta() -> None:
    ui_src = (_MOBILE / "mobile_ui.js").read_text(encoding="utf-8")
    views_src = (_MOBILE / "mobile_views.js").read_text(encoding="utf-8")
    assert '"distill-insights": "商圈与卖进"' in ui_src

    script = f"""
const vm = require('vm');
class N {{
  constructor(t, ns) {{
    this.tagName = ns ? t : String(t).toUpperCase();
    this.childNodes = [];
    this.attrs = {{}};
    this.style = {{}};
    this.dataset = {{}};
    this.listeners = {{}};
    this._cls = new Set();
    this._text = '';
  }}
  get className() {{ return [...this._cls].join(' '); }}
  set className(v) {{ this._cls = new Set(String(v).split(/\\s+/).filter(Boolean)); }}
  get classList() {{
    const s = this;
    return {{ add: (...c) => c.forEach((x) => s._cls.add(x)), remove: (...c) => c.forEach((x) => s._cls.delete(x)), toggle: (x, f) => (f === undefined ? !s._cls.has(x) : f) ? s._cls.add(x) : s._cls.delete(x), contains: (x) => s._cls.has(x) }};
  }}
  set innerHTML(_v) {{ throw new Error('FORBIDDEN innerHTML'); }}
  get textContent() {{ return this._text + this.childNodes.map((c) => c.textContent).join(''); }}
  set textContent(v) {{ this.childNodes = []; this._text = String(v); }}
  replaceChildren(...nodes) {{ this.childNodes = []; this._text = ''; nodes.forEach((n) => this.appendChild(n)); }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  appendChild(c) {{ if (!c) return c; if (c.tagName === '#FRAG') {{ c.childNodes.forEach((x) => this.childNodes.push(x)); c.childNodes = []; return c; }} this.childNodes.push(c); return c; }}
  addEventListener(e, fn) {{ (this.listeners[e] = this.listeners[e] || []).push(fn); }}
}}
function findAll(root, pred, out = []) {{
  if (pred(root)) out.push(root);
  (root.childNodes || []).forEach((c) => findAll(c, pred, out));
  return out;
}}
const noop = () => {{}};
const sandbox = {{
  window: null,
  document: {{
    createElement: (t) => new N(t),
    createElementNS: (ns, t) => new N(t, ns),
    createDocumentFragment: () => new N('#FRAG'),
    body: new N('body'),
  }},
  SMBMobileCharts: {{ barLine: noop, quadrantSection: noop, heatmapCard: noop }},
  SMBAPI: {{ withDemo: (p) => p }},
  console,
}};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext({json.dumps(ui_src)}, sandbox);
vm.runInContext({json.dumps(views_src)}, sandbox);

const jumped = [];
const hostFin = new N('div');
sandbox.window.SMBMobileViews.renderOperations(hostFin, {{
  availability: {{ status: 'ready' }},
  data: {{
    kpi: {{
      total_terminals: 4, ordered_terminal_count: 2, terminal_order_rate_pct: 50,
      terminal_net_sales_cents: 20000, terminal_return_rate_pct: 0,
      avg_store_output_cents: 10000, avg_order_value_cents: 10000, terminal_order_count: 2,
      terminal_gp1_cents: 5000, terminal_gm1_pct: 25, terminal_missing_cost_rows: 0,
    }},
    region_performance: {{ mode: 'dimension', rows: [{{ region_name: '城东线', ordered_terminals: 2, total_terminals: 4, order_rate_pct: 50, order_count: 2, active_skus: 2, net_sales_cents: 20000, share_pct: 100, avg_store_output_cents: 10000, gross_profit_one_cents: 5000, gross_margin_one_pct: 25 }}] }},
    store_performance: {{ total_count: 1, truncated: false, items: [{{ customer_id: 1, store_name: '城东甲店', region_name: '城东线', quadrant: '核心高频店', net_sales_cents: 20000, order_count: 2, avg_order_value_cents: 10000, return_rate_pct: 0, last_doc_no: 'SO-1', detail_url: '/api/workbench/detail-link?doc_ref=sales_order:SO-1', gross_profit_one_cents: 5000, gross_margin_one_pct: 25, has_overdue_ar: true }}] }},
    store_quadrant: {{ items: [] }},
    daily_series: [],
    daily_heatmap: {{ cols: [], rows: [] }},
  }},
}}, {{ goTab: (t) => jumped.push(t) }});

const btns = findAll(hostFin, (n) => n.tagName === 'BUTTON' && n.textContent.includes('顺路三卡'));
if (btns.length) btns[0].listeners.click[0]({{}});

const hostSales = new N('div');
sandbox.window.SMBMobileViews.renderOperations(hostSales, {{
  availability: {{ status: 'ready' }},
  data: {{
    kpi: {{
      total_terminals: 4, ordered_terminal_count: 2, terminal_order_rate_pct: 50,
      terminal_net_sales_cents: 20000, terminal_return_rate_pct: 0,
      avg_store_output_cents: 10000, avg_order_value_cents: 10000, terminal_order_count: 2,
    }},
    region_performance: {{ mode: 'dimension', rows: [{{ region_name: '城东线', ordered_terminals: 2, total_terminals: 4, order_rate_pct: 50, order_count: 2, active_skus: 2, net_sales_cents: 20000, share_pct: 100, avg_store_output_cents: 10000 }}] }},
    store_performance: {{ total_count: 1, truncated: false, items: [{{ customer_id: 1, store_name: '城东甲店', region_name: '城东线', quadrant: '核心高频店', net_sales_cents: 20000, order_count: 2, avg_order_value_cents: 10000, return_rate_pct: 0, last_doc_no: 'SO-1', detail_url: '/api/workbench/detail-link?doc_ref=sales_order:SO-1' }}] }},
    store_quadrant: {{ items: [] }},
    daily_series: [],
    daily_heatmap: {{ cols: [], rows: [] }},
  }},
}}, {{ goTab: noop }});

console.log(JSON.stringify({{ finText: hostFin.textContent, salesText: hostSales.textContent, jumped, distillTitle: sandbox.window.SMBMobileUI.BIZ_TAB_TITLES['distill-insights'] }}));
"""
    res = _run_node(script)
    assert res["distillTitle"] == "商圈与卖进"
    assert res["jumped"] == ["visit-cards"]
    fin_text = str(res["finText"])
    assert "区域 / 线路产出排行" in fin_text
    assert "门店绩效产出榜" in fin_text
    assert "有逾期欠款" in fin_text
    assert "沉默与流失预警门店" not in fin_text
    assert "门店复购提醒清单" not in fin_text
    sales_text = str(res["salesText"])
    assert "毛利" not in sales_text
    assert "逾期欠款" not in sales_text
