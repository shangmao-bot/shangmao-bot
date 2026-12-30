"""WO-43 单元测试：四象限零值防退化、图表渲染几何与无黑话业务字典回归。"""
# ruff: noqa: E501

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from shangmao.api.cockpit_queries import median_quadrant

REPO_ROOT = Path(__file__).resolve().parents[2]
COCKPIT_DIR = REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"


def test_wo43_median_quadrant_zero_degeneracy_never_turns_zero_green() -> None:
    """超过半数商品净销为 0（x_med == 0）时，0 值绝不能落入绿色核心主力品。"""
    items = [
        {"sku": f"Z{i}", "share_pct": 0.0, "distribution_pct": 0.0}
        for i in range(7)
    ] + [
        {"sku": "P1", "share_pct": 60.0, "distribution_pct": 40.0},
        {"sku": "P2", "share_pct": 30.0, "distribution_pct": 25.0},
        {"sku": "P3", "share_pct": 10.0, "distribution_pct": 0.0},
    ]
    labels = ("核心主力品", "高铺低占品", "集中高单品", "长尾待核品")
    out, xm, ym = median_quadrant(items, "share_pct", "distribution_pct", labels)
    assert xm == 0.0
    assert ym == 0.0

    by_sku = {r["sku"]: r["quadrant"] for r in out}
    # 7 个 0 动销品必须落入红色「长尾待核品」，绝不能落入绿色「核心主力品」
    for i in range(7):
        assert by_sku[f"Z{i}"] == "长尾待核品"
    assert by_sku["P1"] == "核心主力品"
    assert by_sku["P2"] == "核心主力品"
    assert by_sku["P3"] == "集中高单品"


def test_wo43_charts_js_quadrant_waterfall_pareto_heatmap_regressions() -> None:
    """在 Node VM 下验证 charts.js 的 P0/P1 修复。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary unavailable")

    js_script = f"""
const fs = require('fs');
const vm = require('vm');

function makeNode(tag) {{
  return {{
    tagName: String(tag || 'div').toUpperCase(),
    className: '',
    attrs: {{}},
    style: {{}},
    children: [],
    listeners: {{}},
    _innerHTML: '',
    _textContent: '',
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return this.attrs[k] ?? null; }},
    appendChild(ch) {{ this.children.push(ch); return ch; }},
    addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
    querySelectorAll(sel) {{
      const res = [];
      const walk = (n) => {{
        if (!n) return;
        if (sel === 'button[data-sc-mode]' && n.tagName === 'BUTTON' && n.attrs['data-sc-mode']) {{
          res.push(n);
        }}
        (n.children || []).forEach(walk);
      }};
      walk(this);
      return res;
    }},
    set innerHTML(v) {{ this._innerHTML = String(v); this.children = []; }},
    get innerHTML() {{ return this._innerHTML; }},
    set textContent(v) {{ this._textContent = String(v); }},
    get textContent() {{ return this._textContent; }},
  }};
}}

const capturedOptions = [];
const sandbox = {{
  window: {{
    innerWidth: 1280,
    innerHeight: 800,
    addEventListener() {{}},
    echarts: {{
      graphic: {{ LinearGradient: function(a,b,c,d,s) {{ return {{ stops: s }}; }} }},
      init(el) {{
        let lastOpt = null;
        return {{
          isDisposed: () => false,
          dispose() {{}},
          resize() {{}},
          setOption(opt) {{
            lastOpt = opt;
            capturedOptions.push({{ el, opt }});
          }},
          _getOpt: () => lastOpt,
        }};
      }},
    }},
  }},
  document: {{
    body: makeNode('body'),
    createElement: (tag) => makeNode(tag),
    createElementNS: (_ns, tag) => makeNode(tag),
  }},
}};
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(COCKPIT_DIR / "charts.js"))}, 'utf8'), sandbox);
const C = sandbox.window.SMBCharts;

// 1. 四象限：待核点必须落入独立灰色系列，绝不进 0 号绿色系列；气泡上限 <= 18；中位线在图内
const scBox = makeNode('div');
const skewedRows = [];
for (let i = 0; i < 12; i++) {{
  skewedRows.push({{
    label: '普通店' + i,
    x: 1000 * (i + 1),
    y: 5 + i,
    size: 5 + i * 2,
    quadrant: i < 6 ? '待激活店' : '核心高频店',
  }});
}}
skewedRows.push({{ label: '超大户', x: 500000, y: 300, size: 200, quadrant: '核心高频店' }});
skewedRows.push({{ label: '缺数待核店', x: 3000, y: 10, size: 10, quadrant: '待核' }});
C.scatterQuadrant(scBox, {{
  rows: skewedRows,
  xMedian: 6000,
  yMedian: 11,
  xLabel: '净销售额',
  yLabel: '下单频次',
  quadLabels: ['核心高频店', '高潜培育店', '低频大单店', '待激活店'],
  formatX: C.fmtYuan,
}});
const scOpt = capturedOptions[capturedOptions.length - 1].opt;
const greenSeries = scOpt.series[0];
const pendingSeries = scOpt.series.find((s) => s.name === '待核 / 边界');
if (!pendingSeries || pendingSeries.data.length !== 1) {{
  throw new Error('pending point did not enter dedicated grey series');
}}
if (greenSeries.data.some((d) => d._raw && d._raw.quadrant === '待核')) {{
  throw new Error('pending point leaked into green series 0');
}}
const maxBubble = greenSeries.symbolSize([0, 0, 200]);
if (maxBubble > 18.1 || maxBubble < 17) {{
  throw new Error('bubble diameter out of [7, 18]: ' + maxBubble);
}}
const anchor = scOpt.series.find((s) => s.markLine);
if (!anchor || anchor.markLine.data.some((m) => m.label.position !== 'insideEndTop')) {{
  throw new Error('markLine labels must use insideEndTop');
}}
if (!scBox._innerHTML && !scBox.children.some((c) => c.className === 'sc-bar')) {{
  throw new Error('skewed scatter missing focus/rank toolbar');
}}
if (!scOpt.dataZoom || !scOpt.dataZoom.length) {{
  throw new Error('skewed scatter should default to focus dataZoom');
}}

// 2. 瀑布图：0 退货必须走 neutral kind=3（灰色细线 + 文本 '0'），绝不是绿色 '+0'
const wfBox = makeNode('div');
C.waterfall(wfBox, {{
  rows: [
    {{ label: '毛销售额', value: 100000, total: true }},
    {{ label: '销退扣减', value: 0, total: false }},
    {{ label: '净销售额', value: 100000, total: true }},
  ],
}});
const wfOpt = capturedOptions[capturedOptions.length - 1].opt;
const zeroDatum = wfOpt.series[0].data[1];
if (zeroDatum.value[4] !== 3) {{
  throw new Error('zero delta waterfall step expected kind=3, got ' + zeroDatum.value[4]);
}}
const renderedZero = wfOpt.series[0].renderItem({{}}, {{
  value: (k) => zeroDatum.value[k],
  size: () => [80, 0],
  coord: ([x, y]) => [x * 80 + 40, 200 - y / 1000],
}});
if (renderedZero.children[0].style.fill !== '#94a3b8' || renderedZero.children[1].style.text !== '0') {{
  throw new Error('zero waterfall rendered wrong style/text: ' + JSON.stringify(renderedZero));
}}

// 3. 帕累托图：横轴优先显示中文品名（非条码）且过滤 0 动销柱
const prBox = makeNode('div');
C.pareto(prBox, {{
  rows: [
    {{ sku: '691044299011', product_name: '伊利纯牛奶250ml', net_sales_cents: 50000, cum_share_pct: 80.0 }},
    {{ sku: '6922577705307', product_name: '滞销零动销奶', net_sales_cents: 0, cum_share_pct: 80.0 }},
  ],
}});
const prOpt = capturedOptions[capturedOptions.length - 1].opt;
if (prOpt.xAxis.data.length !== 1 || prOpt.xAxis.data[0].includes('6910442')) {{
  throw new Error('pareto xAxis should show product name and drop 0 bars: ' + JSON.stringify(prOpt.xAxis.data));
}}

// 4. 原生 SVG 热力图：动态 padL + 旋转列头 + 保留 data-cell="pending" / "value"
const hmBox = makeNode('div');
C.heatmap(hmBox, {{
  cols: ['2026-W41', '2026-W42', '2026-W43', '2026-W44', '2026-W45', '2026-W46', '2026-W47', '2026-W48', '2026-W49'],
  rows: [
    {{ name: '这是一个非常长的超市名称测试左栏不裁字', values_cents: [10000, 0, null, 2000, 0, 0, 0, 0, 0] }},
  ],
}});
const svg = hmBox.children[0];
const texts = svg.children.filter((n) => n.tagName === 'TEXT');
const hasPending = texts.some((t) => t.attrs['data-cell'] === 'pending' && t.textContent === '待核');
const hasZeroVal = texts.some((t) => t.attrs['data-cell'] === 'value' && t.textContent === '0');
const hasRotatedCol = texts.some((t) => (t.attrs.transform || '').includes('rotate(-28'));
if (!hasPending || !hasZeroVal || !hasRotatedCol) {{
  throw new Error('heatmap regression failed: pending=' + hasPending + ' zero=' + hasZeroVal + ' rot=' + hasRotatedCol);
}}
console.log('WO43_CHARTS_OK');
"""
    proc = subprocess.run([node, "-e", js_script], capture_output=True, text=True)
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "WO43_CHARTS_OK" in proc.stdout


def test_wo43_app_js_plain_chinese_nav_folding_and_margin_color() -> None:
    """在 Node VM 下验证 app.js 导航折叠、仓库筛选清空、毛利率区间色与零库表名。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary unavailable")

    js_script = f"""
const fs = require('fs');
const vm = require('vm');

const els = Object.create(null);
function makeEl(id) {{
  if (els[id]) return els[id];
  const node = {{
    id,
    value: '',
    disabled: false,
    href: '',
    textContent: '',
    _innerHTML: '',
    dataset: {{}},
    style: {{}},
    options: [{{ textContent: '全部商品' }}],
    listeners: {{}},
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); }},
      remove(c) {{ this._set.delete(c); }},
      toggle(c, f) {{ if (f === true) this._set.add(c); else if (f === false) this._set.delete(c); else if (this._set.has(c)) this._set.delete(c); else this._set.add(c); }},
    }},
    set innerHTML(v) {{ this._innerHTML = String(v); }},
    get innerHTML() {{ return this._innerHTML; }},
    setAttribute() {{}},
    appendChild() {{}},
    addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
    querySelectorAll() {{ return []; }},
  }};
  els[id] = node;
  return node;
}}

const docListeners = {{}};
const sandbox = {{
  Promise,
  setTimeout,
  window: {{
    SMBAPI: {{
      withDemo: (p) => p,
      openDetailLink: async () => {{}},
      get: (path) => {{
        if (path === '/api/workbench/bootstrap') {{
          return Promise.resolve({{
            tenant_source: '企业数据',
            user_id: 'owner',
            role: 'boss',
            coverage_summary: {{ history_days: 70, date_range: ['2026-09-20', '2026-11-28'], quarantine_pending_rows: 0 }},
            filters: {{
              default_period_start: '2026-11-01',
              default_period_end: '2026-12-01',
              months: ['2026-11'],
              dimensions: [{{ dim_key: 'route', name: '业务线路', target_entity_type: 'customer', nodes: [] }}],
              warehouses: ['主仓'],
              categories: ['奶制品'],
              skus: [{{ sku: '691044', name: '纯牛奶', base_category: '奶制品' }}],
              skus_total_count: 1200,
            }},
            tabs: [
              {{ id: 'overview', title: '总览', status: 'ready', badge_count: 0, badge_level: 'info' }},
              {{ id: 'products', title: '商品', status: 'ready', badge_count: 0, badge_level: 'info' }},
              {{ id: 'fulfillment', title: '仓配履约与盘点', status: 'locked', badge_count: 0, badge_level: 'info' }},
              {{ id: 'expenses-roi', title: '费用与投产', status: 'locked', badge_count: 0, badge_level: 'info' }},
            ],
          }});
        }}
        if (path === '/api/workbench/overview') {{
          return Promise.resolve({{
            availability: {{ status: 'ready', missing_tables: ['std_deliveries', 'fin_fee_ledger'], missing_dimensions: [] }},
            disclosure: {{ cutoff_at: '2026-11-28', caliber_note: '测试口径' }},
            data: {{
              verdict: '经营正常',
              kpi: {{
                net_sales_cents: 1000000,
                gross_sales_cents: 1000000,
                returns_cents: 0,
                return_rate_pct: 0,
                return_coverage_status: 'complete',
                valid_order_count: 10,
                active_store_count: 5,
                active_sku_count: 3,
                gross_profit_one_cents: 250000,
                gross_margin_one_pct: 25.0,
                covered_cost_rows: 10,
                total_cost_rows: 10,
                cost_coverage_status: 'full',
              }},
              lifecycle_summary: {{ new: 1, active: 4, silent: 0, churn_risk: 0, never_ordered: 0 }},
              distribution_summary: {{ distribution_rate: 0.85, terminal_base_count: 5 }},
              distribution_mode: 'order_route',
              route_distribution: [{{ name: '北区', net_sales_cents: 1000000 }}],
              alerts: [],
              modules: [
                {{ id: 'l1_sales', title: '销售与门店经营', stage: 'L1', status: 'ready' }},
                {{ id: 'l1_efficiency', title: '业务员与开单人效', stage: 'L1', status: 'partial' }},
                {{ id: 'l1_stock', title: '库存健康监控', stage: 'L1', status: 'ready' }},
                {{ id: 'l2_fulfill', title: '仓配发货与盘点', stage: 'L2', status: 'locked' }},
                {{ id: 'l3_finance', title: '财务毛利与回款', stage: 'L3', status: 'locked' }},
              ],
            }},
          }});
        }}
        return Promise.resolve({{
          availability: {{ status: 'locked', missing_tables: ['std_deliveries', 'fin_fee_ledger'], missing_dimensions: [], unlock_hint: '请导入 std_deliveries' }},
          disclosure: {{}},
          data: {{}},
        }});
      }},
    }},
    SMBCharts: {{
      disposeAll() {{}},
      fmtYuan: (v) => (v == null ? '待核' : '¥' + (v / 100).toFixed(2)),
      fmtShortYuan: (v) => String(v),
      fmtWan: (v) => '¥' + (v / 1000000).toFixed(2) + '万',
      hbar() {{}}, gauge() {{}}, donut() {{}}, sankey() {{}},
    }},
  }},
  document: {{
    getElementById: (id) => makeEl(id),
    createElement: (tag) => makeEl('_tmp_' + tag),
    querySelectorAll: () => [],
    addEventListener: (ev, fn) => {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
  }},
}};
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
sandbox.URLSearchParams = URLSearchParams;
sandbox.window.location = {{ search: '' }};
const networkMocks = sandbox.window.SMBAPI;
vm.runInContext(fs.readFileSync({json.dumps(str(COCKPIT_DIR / "api.js"))}, 'utf8'), sandbox);
Object.assign(sandbox.window.SMBAPI, networkMocks);
vm.runInContext(fs.readFileSync({json.dumps(str(COCKPIT_DIR / "app.js"))}, 'utf8'), sandbox);

(async () => {{
  makeEl('flt-wh').value = '主仓';
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 25));

  // 1. locked tabs 必须折叠进「待开通 (2)」下拉，而非铺满一级导航
  if (!els['hd-sub'].textContent.endsWith('2026-11-30')) {{
    throw new Error('header must use the last included day: ' + els['hd-sub'].textContent);
  }}
  const navHtml = els['ck-nav'].innerHTML;
  if (!navHtml.includes('待开通 (2)') || navHtml.includes('data-tab="fulfillment"')) {{
    throw new Error('locked tabs were not folded into dropdown: ' + navHtml);
  }}
  // 2. 非采购/仓配页，仓库筛选必须被清空且禁用
  if (!els['flt-wh'].disabled || els['flt-wh'].value !== '') {{
    throw new Error('warehouse filter must be cleared on overview tab');
  }}
  // 3. 总览页：不得含「六大」/「数据契约与本体」，且 25% 毛利率必须用绿色 #1f9d55（非红色 #d9363e）
  const mainHtml = els['ck-main'].innerHTML;
  if (mainHtml.includes('六大') || mainHtml.includes('数据契约与本体')) {{
    throw new Error('engineering card or hardcoded 六大 still present in overview');
  }}
  if (!mainHtml.includes('#1f9d55') || mainHtml.includes('color:#d9363e">25.0%')) {{
    throw new Error('25% gross margin was colored red instead of green');
  }}
  // 4. 禁词校验：总览正文绝不含 null / undefined / NaN / std_ / fin_
  for (const bad of ['null', 'undefined', 'NaN', 'std_deliveries', 'fin_fee_ledger']) {{
    if (mainHtml.includes(bad)) {{
      throw new Error('forbidden token leaked in overview HTML: ' + bad);
    }}
  }}
  // 5. 模块演进卡 data-goto 必须按 m.id 精确映射 5 个目标视角，绝不全部回落到 data-ontology
  for (const [mTitle, expTab] of [
    ['销售与门店经营', 'operations'],
    ['业务员与开单人效', 'efficiency'],
    ['库存健康监控', 'procurement'],
    ['仓配发货与盘点', 'fulfillment'],
    ['财务毛利与回款', 'finance'],
  ]) {{
    const idx = mainHtml.indexOf(mTitle);
    const seg = idx >= 0 ? mainHtml.slice(Math.max(0, idx - 140), idx) : '';
    if (!seg.includes(`data-goto="${{expTab}}"`)) {{
      throw new Error(`module card ${{mTitle}} expected data-goto=${{expTab}}, got: ${{seg}}`);
    }}
  }}
  console.log('WO43_APP_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node, "-e", js_script], capture_output=True, text=True)
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "WO43_APP_OK" in proc.stdout


def test_wo43_efficiency_large_rep_layout_and_heatmap_scale_regression() -> None:
    """回归锁死人效大团队排版修复：排行 Top-N 防压扁、热力图 1:1 防放大与 V2 导航入口。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary unavailable")

    js_script = f"""
const fs = require('fs');
const vm = require('vm');

function makeNode(tag) {{
  return {{
    tagName: String(tag || 'div').toUpperCase(),
    className: '',
    clientWidth: 1200,
    attrs: {{}},
    style: {{}},
    children: [],
    listeners: {{}},
    _innerHTML: '',
    _textContent: '',
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return this.attrs[k] ?? null; }},
    appendChild(ch) {{ this.children.push(ch); return ch; }},
    addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
    querySelectorAll() {{ return []; }},
    set innerHTML(v) {{ this._innerHTML = String(v); this.children = []; }},
    get innerHTML() {{ return this._innerHTML; }},
    set textContent(v) {{ this._textContent = String(v); }},
    get textContent() {{ return this._textContent; }},
  }};
}}

let lastHbarOpt = null;
let lastHbarHeight = '';
const sandbox = {{
  window: {{
    innerWidth: 1440,
    innerHeight: 900,
    addEventListener() {{}},
    echarts: {{
      graphic: {{ LinearGradient: function(a,b,c,d,s) {{ return {{ stops: s }}; }} }},
      init(el) {{
        return {{
          isDisposed: () => false,
          dispose() {{}},
          resize() {{}},
          setOption(opt) {{
            lastHbarOpt = opt;
            lastHbarHeight = el.style.height;
          }},
        }};
      }},
    }},
  }},
  document: {{
    body: makeNode('body'),
    createElement: (tag) => makeNode(tag),
    createElementNS: (_ns, tag) => makeNode(tag),
  }},
}};
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(COCKPIT_DIR / "charts.js"))}, 'utf8'), sandbox);
const C = sandbox.window.SMBCharts;

// 1. hbar 传入 2262 位业务员时必须截断（默认 <=20）且动态给足行高，绝不压成黑条
const rankBox = makeNode('div');
const manyReps = Array.from({{ length: 2262 }}, (_, i) => ({{ label: 'rep-' + (i + 1), value: (2262 - i) * 1000 }}));
C.hbar(rankBox, {{ rows: manyReps, height: 320 }});
if (!lastHbarOpt || lastHbarOpt.yAxis.data.length !== 20) {{
  throw new Error('hbar expected 20 capped bars, got ' + (lastHbarOpt && lastHbarOpt.yAxis.data.length));
}}
const hPx = parseInt(String(lastHbarHeight || '0'), 10);
if (hPx < 500) {{
  throw new Error('hbar height too small for 20 bars: ' + lastHbarHeight);
}}

// 2. heatmap 5 列宽屏必须按 1:1 像素宽高绘制（非 width="100%" 放大 2.3x），超 14 行自动纵向滚动
const hmBox = makeNode('div');
const heatRows = Array.from({{ length: 20 }}, (_, i) => ({{
  name: 'rep-' + String(i + 1).padStart(2, '0'),
  values_cents: [1900000, 20100000, 32700000, 12500000, 3800000],
}}));
C.heatmap(hmBox, {{ cols: ['2026-W40', '2026-W41', '2026-W42', '2026-W43', '2026-W44'], rows: heatRows }});
const svg = hmBox.children[0];
if (!svg || svg.attrs.width === '100%' || Number(svg.attrs.width) > 900) {{
  throw new Error('heatmap svg should use explicit compact pixel width, got: ' + JSON.stringify(svg && svg.attrs));
}}
if (hmBox.style.overflowY !== 'auto' || hmBox.style.maxHeight !== '460px') {{
  throw new Error('tall heatmap missing scroll guard: ' + JSON.stringify(hmBox.style));
}}
console.log('EFFICIENCY_LAYOUT_OK');
"""
    proc = subprocess.run([node, "-e", js_script], capture_output=True, text=True)
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "EFFICIENCY_LAYOUT_OK" in proc.stdout

    app_src = (COCKPIT_DIR / "app.js").read_text(encoding="utf-8")
    assert "(d.ranking || []).slice(0, 15)" in app_src
    assert "(d.weekly_matrix || []).slice(0, 20)" in app_src
    assert "btn-toggle-all-reps" in app_src
    html_src = (COCKPIT_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="hd-v2-link"' in html_src
    assert 'href="/v2"' in html_src
