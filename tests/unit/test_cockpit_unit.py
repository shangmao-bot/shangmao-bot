"""WO-28 驾驶舱工作台单元测试（纯算术/权限矩阵/离线UTF-8静态资产校验）。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from shangmao.api.cockpit_auth import (
    ALL_ROLES,
    FINANCE_ROLES,
    STAFF_ROLE_SET,
    TAB_ROLES,
    ViewerContext,
    contains_sensitive_sales_keys,
    require_roles,
)
from shangmao.api.cockpit_queries import (
    median_quadrant,
    round_decimal_buckets,
    safe_ratio_pct,
)

pytestmark = pytest.mark.unit


def test_safe_ratio_pct_and_bucket_conservation() -> None:
    assert safe_ratio_pct(1, 3) == 33.33
    assert safe_ratio_pct(10, 0) is None
    assert safe_ratio_pct(10, -5) is None

    buckets = round_decimal_buckets(
        [("W1", Decimal("100.4")), ("W2", Decimal("100.4")), ("W3", Decimal("100.4"))]
    )
    assert sum(buckets.values()) == 301


def test_median_quadrant_classification() -> None:
    items = [
        {"name": "A", "x": 100, "y": 10},
        {"name": "B", "x": 10, "y": 10},
        {"name": "C", "x": 100, "y": 1},
        {"name": "D", "x": 10, "y": 1},
    ]
    out, xm, ym = median_quadrant(items, "x", "y")
    assert xm == 55.0
    assert ym == 5.5
    by_name = {i["name"]: i["quadrant"] for i in out}
    assert by_name == {
        "A": "明星核心",
        "B": "高潜培育",
        "C": "走量低效",
        "D": "待核收缩",
    }


def test_role_matrix_and_sensitive_key_scanner() -> None:
    assert TAB_ROLES["finance"] == FINANCE_ROLES
    assert TAB_ROLES["expenses-roi"] == FINANCE_ROLES
    assert TAB_ROLES["data-ontology"] == STAFF_ROLE_SET
    assert TAB_ROLES["efficiency"] == ALL_ROLES

    sales_v = ViewerContext("t1", "rep-1", "sales", False)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        require_roles(sales_v, FINANCE_ROLES)
    assert exc.value.status_code == 403

    assert contains_sensitive_sales_keys({"a": [{"gross_profit_one_cents": 1}]}) == [
        "gross_profit_one_cents"
    ]
    assert contains_sensitive_sales_keys({"a": [{"net_sales_cents": 100}]}) == []


def test_cockpit_static_assets_utf8_and_zero_external_cdn() -> None:
    cockpit_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "shangmao"
        / "api"
        / "static"
        / "cockpit"
    )
    expected = {
        "index.html",
        "cockpit.css",
        "target_profit.css",
        "charts.js",
        "api.js",
        "target_profit.js",
        "app.js",
    }
    actual = {p.name for p in cockpit_dir.iterdir() if p.is_file()}
    assert expected <= actual

    for name in expected:
        raw = (cockpit_dir / name).read_bytes()
        text = raw.decode("utf-8").replace("http://www.w3.org/2000/svg", "")
        assert not re.search(r"https?://", text, re.IGNORECASE), f"{name} 存在外网 URL"


def test_wo28d_charts_and_api_escape_xss_and_render_pending_not_zero() -> None:
    node = shutil.which("node")
    assert node, "需要本机 node 运行前端图表与转义回归测试"
    cockpit_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "shangmao"
        / "api"
        / "static"
        / "cockpit"
    )
    js_script = f"""
const fs = require('fs');
const vm = require('vm');
function makeNode(tag) {{
  return {{
    tagName: tag,
    children: [],
    attrs: {{}},
    style: {{}},
    listeners: {{}},
    _innerHTML: '',
    textContent: '',
    set innerHTML(v) {{ this._innerHTML = String(v); if (v === '') this.children = []; }},
    get innerHTML() {{ return this._innerHTML; }},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    appendChild(ch) {{ this.children.push(ch); return ch; }},
    addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
  }};
}}
const bodyChildren = [];
const sandbox = {{
  window: {{
    innerWidth: 1280,
    innerHeight: 800,
    location: {{ search: '' }},
    SMBCharts: null,
    SMBAPI: null,
  }},
  document: {{
    body: {{ appendChild(n) {{ bodyChildren.push(n); }} }},
    createElement(tag) {{ return makeNode(tag); }},
    createElementNS(ns, tag) {{ return makeNode(tag); }},
  }},
  URLSearchParams,
  fetch: async (url) => ({{
    ok: !url.includes('403') && !url.includes('422'),
    status: url.includes('403') ? 403 : url.includes('422') ? 422 : 200,
    json: async () => url.includes('403')
      ? {{ detail: '<img src=x onerror=alert(1)>' }}
      : url.includes('422')
        ? {{ detail: [{{ msg: 'period_start invalid' }}] }}
        : {{
            doc: 'SO<script>1</script>',
            source: '<b>企业</b>',
            detail: {{ note: '<script>alert(1)</script>' }},
          }},
  }}),
}};
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(cockpit_dir / "charts.js"))}, 'utf8'), sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(cockpit_dir / "api.js"))}, 'utf8'), sandbox);

const C = sandbox.window.SMBCharts;
const API = sandbox.window.SMBAPI;
const xss = '<img src=x onerror=alert(1)>';

const box1 = makeNode('div');
C.hbar(box1, {{ rows: [{{ label: xss, value: 1200 }}] }});
const svg1 = box1.children[0];
const rect1 = svg1.children.find((n) => n.tagName === 'rect');
rect1.listeners.mousemove[0]({{ clientX: 10, clientY: 10 }});
function collectText(n) {{
  if (!n) return '';
  return String(n.textContent || '') + (n.children || []).map(collectText).join('');
}}
function hasTag(n, tag) {{
  if (!n) return false;
  if (String(n.tagName || '').toLowerCase() === tag) return true;
  return (n.children || []).some((c) => hasTag(c, tag));
}}
const tipNode = bodyChildren[0];
if (tipNode.innerHTML !== '') {{
  throw new Error('tooltip must not use innerHTML: ' + tipNode.innerHTML);
}}
const tipTxt1 = collectText(tipNode);
if (hasTag(tipNode, 'img') || !tipTxt1.includes(xss)) {{
  throw new Error('XSS not isolated as textContent in tooltip: ' + tipTxt1);
}}

const box2 = makeNode('div');
C.funnelCompare(box2, {{
  rows: [
    {{ label: '订货基础量', value: 100 }},
    {{ label: '签收基础量', value: null, pending: true }},
  ],
}});
const svg2 = box2.children[0];
const rects2 = svg2.children.filter((n) => n.tagName === 'rect');
const texts2 = svg2.children.filter((n) => n.tagName === 'text').map((n) => n.textContent);
if (rects2.length !== 1) throw new Error('pending item must not draw rect, got ' + rects2.length);
if (!texts2.includes('待核') || texts2.includes('0')) {{
  throw new Error('pending label wrong: ' + JSON.stringify(texts2));
}}

// WO-37: heatmap 区分待核(null)与显式0，barLine 对 null 柱不绘 ¥0.00，hbar 不截断长标签
const boxHeat = makeNode('div');
C.heatmap(boxHeat, {{
  cols: ['2026-W41', '2026-W42', '2026-W43'],
  rows: [{{ name: '0007 合成青茶', values_cents: [null, 0, 2100] }}],
}});
const svgHeat = boxHeat.children[0];
const heatTexts = svgHeat.children.filter((n) => n.tagName === 'text').map((n) => n.textContent);
if (!heatTexts.includes('待核') || !heatTexts.includes('0') || !heatTexts.includes('21')) {{
  throw new Error('heatmap pending/zero/value text mismatch: ' + JSON.stringify(heatTexts));
}}
const pendingCellText = svgHeat.children.find(
  (n) => n.tagName === 'text' && n.textContent === '待核',
);
pendingCellText.listeners.mousemove[0]({{ clientX: 12, clientY: 12 }});
const heatTipTxt = collectText(tipNode);
if (tipNode.innerHTML !== '' || !heatTipTxt.includes('待核') || heatTipTxt.includes('¥0.00')) {{
  throw new Error('heatmap pending tooltip wrong: ' + heatTipTxt);
}}

const boxLong = makeNode('div');
C.hbar(boxLong, {{ rows: [{{ label: '全量实发待核（已证 15）', value: 15 }}] }});
const longTexts = boxLong.children[0].children
  .filter((n) => n.tagName === 'text')
  .map((n) => n.textContent);
if (!longTexts.includes('全量实发待核（已证 15）')) {{
  throw new Error('hbar long label truncated: ' + JSON.stringify(longTexts));
}}

const boxBarNull = makeNode('div');
C.barLine(boxBarNull, {{
  rows: [
    {{ label: '10-05', barValue: null, lineValue: 1 }},
    {{ label: '10-12', barValue: 2100, lineValue: 2 }},
  ],
}});
const barNullRect = boxBarNull.children[0].children.find((n) => n.tagName === 'rect');
barNullRect.listeners.mousemove[0]({{ clientX: 15, clientY: 15 }});
const barTipTxt = collectText(tipNode);
if (tipNode.innerHTML !== '' || !barTipTxt.includes('待核') || barTipTxt.includes('¥0.00')) {{
  throw new Error('barLine null bar tooltip wrong: ' + barTipTxt);
}}

// WO-39: 全图表三态（null->待核 vs 0->0）横向扫清测试
if (C.fmtYuan(null) !== '待核' || C.fmtYuan(0) !== '¥0.00') {{
  throw new Error('fmtYuan null/0 mismatch');
}}
if (C.fmtShortYuan(null) !== '待核' || C.fmtShortYuan(0) !== '0') {{
  throw new Error('fmtShortYuan null/0 mismatch');
}}
const boxHbarNull = makeNode('div');
C.hbar(boxHbarNull, {{
  rows: [
    {{ label: '退货率待核客户', value: null }},
    {{ label: '明确零退货客户', value: 0 }},
  ],
  formatValue: (v, r) => (r.pending || v == null ? '待核' : `${{Number(v).toFixed(2)}}%`),
}});
const hbarNullTexts = boxHbarNull.children[0].children
  .filter((n) => n.tagName === 'text')
  .map((n) => n.textContent);
if (!hbarNullTexts.includes('待核') || !hbarNullTexts.includes('0.00%')) {{
  throw new Error('hbar null vs 0 mismatch: ' + JSON.stringify(hbarNullTexts));
}}
const boxGaugeNull = makeNode('div');
C.gauge(boxGaugeNull, {{ value: null }});
const gaugeNullTexts = boxGaugeNull.children[0].children
  .filter((n) => n.tagName === 'text')
  .map((n) => n.textContent);
if (!gaugeNullTexts.includes('待核')) {{
  throw new Error('gauge null mismatch: ' + JSON.stringify(gaugeNullTexts));
}}
const boxGaugeZero = makeNode('div');
C.gauge(boxGaugeZero, {{ value: 0 }});
const gaugeZeroTexts = boxGaugeZero.children[0].children
  .filter((n) => n.tagName === 'text')
  .map((n) => n.textContent);
if (!gaugeZeroTexts.includes('0.0%')) {{
  throw new Error('gauge 0 mismatch: ' + JSON.stringify(gaugeZeroTexts));
}}
const boxScNull = makeNode('div');
C.scatterQuadrant(boxScNull, {{
  rows: [{{ label: '缺净销商品', x: null, y: 100 }}],
}});
const boxScNullTxt = collectText(boxScNull);
if (boxScNull.innerHTML !== '' || !boxScNullTxt.includes('待核')) {{
  throw new Error('scatterQuadrant null emptyText mismatch: ' + boxScNullTxt);
}}

(async () => {{
  let modalTitle = '', modalHtml = '';
  const show = (t, h) => {{ modalTitle = t; modalHtml = h; }};
  await API.openDetailLink('sales_order:1', '/d?ok=1', show);
  if (modalHtml.includes('<script>') || !modalHtml.includes('&lt;script&gt;')) {{
    throw new Error('detail modal XSS not escaped: ' + modalHtml);
  }}
  await API.openDetailLink('sales_order:2', '/d?403=1', show);
  if (modalHtml.includes('<img') || !modalHtml.includes('&lt;img')) {{
    throw new Error('error modal XSS not escaped: ' + modalHtml);
  }}
  let err422 = '';
  try {{
    await API.get('/api/workbench/overview?422=1');
  }} catch (e) {{
    err422 = e.message;
  }}
  if (err422.includes('[object Object]') || !err422.includes('period_start invalid')) {{
    throw new Error('422 array detail format bad: ' + err422);
  }}
  console.log('NODE_TESTS_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node, "-e", js_script], capture_output=True, text=True)
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "NODE_TESTS_OK" in proc.stdout


def test_wo42_4_offline_echarts_hybrid_and_favicon() -> None:
    import hashlib

    node = shutil.which("node")
    assert node, "需要本机 node 运行 ECharts 混合渲染单测"
    cockpit_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "shangmao"
        / "api"
        / "static"
        / "cockpit"
    )
    ec_path = cockpit_dir / "echarts.min.js"
    assert ec_path.is_file()
    ec_bytes = ec_path.read_bytes()
    assert len(ec_bytes) > 100_000
    ec_text = ec_bytes.decode("utf-8")
    assert "6.1.0" in ec_text
    assert (
        hashlib.sha256(ec_bytes).hexdigest()
        == "b66b25aeb4df84e33199dc21694014d336d222cbd9deb0e5a7c14bd6aa0d0fd0"
    )
    notices = (cockpit_dir / "THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
    assert "Apache ECharts 6.1.0" in notices
    assert "ZRender" in notices
    assert "tslib" in notices
    assert "Apache License" in notices
    assert "Version 2.0" in notices
    assert "Redistribution and use in source and binary forms" in notices
    assert "Microsoft Corporation" in notices

    # /favicon.ico 返回 200 image/svg+xml（消除浏览器 404 控制台错误）
    from fastapi.testclient import TestClient

    from shangmao.api.app import create_app

    client = TestClient(create_app())
    fav = client.get("/favicon.ico")
    assert fav.status_code == 200
    assert "image/svg+xml" in fav.headers.get("content-type", "")
    assert "<svg" in fav.text

    js_script = f"""
const fs = require('fs');
const vm = require('vm');
function makeNode(tag) {{
  return {{
    tagName: tag,
    children: [],
    attrs: {{}},
    style: {{}},
    listeners: {{}},
    _innerHTML: '',
    textContent: '',
    set innerHTML(v) {{ this._innerHTML = String(v); if (v === '') this.children = []; }},
    get innerHTML() {{ return this._innerHTML; }},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    appendChild(ch) {{ this.children.push(ch); return ch; }},
    addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
  }};
}}
const calls = [];
let disposed = 0;
const sandbox = {{
  window: {{
    innerWidth: 1280,
    innerHeight: 800,
    location: {{ search: '' }},
    addEventListener() {{}},
    echarts: {{
      graphic: {{ LinearGradient: function(a, b, c, d, stops) {{ this.stops = stops; }} }},
      init(el) {{
        let opt = null;
        let isDisp = false;
        const inst = {{
          setOption(o) {{ opt = o; calls.push({{ el, opt: o }}); }},
          resize() {{}},
          isDisposed() {{ return isDisp; }},
          dispose() {{ isDisp = true; disposed += 1; }},
        }};
        return inst;
      }},
    }},
    SMBCharts: null,
  }},
  document: {{
    body: {{ appendChild() {{}} }},
    createElement(tag) {{ return makeNode(tag); }},
    createElementNS(ns, tag) {{ return makeNode(tag); }},
  }},
}};
sandbox.window.window = sandbox.window;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(cockpit_dir / "charts.js"))}, 'utf8'), sandbox);
const C = sandbox.window.SMBCharts;

const xss = '<img src=x onerror=alert(1)>';
C.hbar(makeNode('div'), {{
  rows: [{{ label: xss, value: 1200 }}, {{ label: '待核项', value: null }}],
}});
const hbarOpt = calls[0].opt;
const tipXss = hbarOpt.tooltip.formatter({{ data: hbarOpt.series[0].data[1] }});
if (tipXss.includes('<img') || !tipXss.includes('&lt;img')) {{
  throw new Error('ECharts hbar tooltip XSS not escaped: ' + tipXss);
}}
const tipPend = hbarOpt.tooltip.formatter({{ data: hbarOpt.series[0].data[0] }});
if (!tipPend.includes('待核')) {{
  throw new Error('ECharts hbar pending tooltip wrong: ' + tipPend);
}}

C.barLine(makeNode('div'), {{
  rows: [
    {{ label: '2026-W40', barValue: null, lineValue: 5 }},
    {{ label: '2026-W41', barValue: 32000, lineValue: 8 }},
  ],
  barName: '日均净销售',
  lineName: '有单终端数',
}});
const blTip = calls[1].opt.tooltip.formatter([{{ dataIndex: 0 }}]);
if (!blTip.includes('待核') || blTip.includes('¥0.00')) {{
  throw new Error('ECharts barLine pending tooltip wrong: ' + blTip);
}}

C.gauge(makeNode('div'), {{ value: 88.5, label: '铺货优秀' }});
C.donut(makeNode('div'), {{
  rows: [{{ label: '活跃店', value: 482 }}, {{ label: '沉默预警', value: 70 }}],
}});
C.sankey(makeNode('div'), {{
  nodes: [{{ name: '退前毛销售' }}, {{ name: '期间净销售' }}],
  links: [{{ source: '退前毛销售', target: '期间净销售', value: 10000 }}],
  rootName: '退前毛销售',
  rootValue: 10000,
}});
C.radar(makeNode('div'), {{
  indicators: [{{ name: 'A', max: 100 }}, {{ name: 'B', max: 100 }}, {{ name: 'C', max: 100 }}],
  values: [80, 70, 90],
}});
const radarTip = calls[5].opt.tooltip.formatter({{ name: 'R', value: [xss, 70, 90] }});
if (radarTip.includes('<img') || !radarTip.includes('&lt;img')) {{
  throw new Error('radar tooltip XSS not escaped: ' + radarTip);
}}
C.waterfall(makeNode('div'), {{
  rows: [
    {{ label: '毛销售', value: 10000, total: true }},
    {{ label: '已核成本', value: -12000 }},
    {{ label: '毛利一', value: -2000, total: true }},
    {{ label: '毛利二', value: null, pending: true }},
  ],
}});
const wfData = calls[6].opt.series[0].data;
if (
  wfData[0]._low !== 0 || wfData[0]._high !== 10000 ||
  wfData[1]._low !== -2000 || wfData[1]._high !== 10000 ||
  wfData[2]._low !== -2000 || wfData[2]._high !== 0 ||
  wfData[3]._pending !== true
) {{
  throw new Error('waterfall cross-zero bounds wrong: ' + JSON.stringify(wfData));
}}
// P2-H: 实际执行 renderItem 校验像素坐标有限且非 NaN
const wfRender = calls[6].opt.series[0].renderItem;
wfData.forEach((dRow) => {{
  const fakeApi = {{
    value: (k) => dRow.value[k],
    size: () => [80, 0],
    coord: ([ix, val]) => [100 + ix * 80, 200 - val / 100],
  }};
  const g = wfRender({{}}, fakeApi);
  const rect = g.children[0];
  if (!Number.isFinite(rect.shape.x) || !Number.isFinite(rect.shape.y) || rect.shape.height <= 0) {{
    throw new Error('waterfall renderItem bad rect: ' + JSON.stringify(rect));
  }}
}});
// 全负瀑布图的待核占位应位于零线下方（不溢出顶部绘图区）
C.waterfall(makeNode('div'), {{
  rows: [
    {{ label: '净亏损', value: -3000, total: true }},
    {{ label: '毛利二', value: null, pending: true }},
  ],
}});
const negWfRender = calls[7].opt.series[0].renderItem;
const negPendRow = calls[7].opt.series[0].data[1];
const negPendGroup = negWfRender({{}}, {{
  value: (k) => negPendRow.value[k],
  size: () => [80, 0],
  coord: ([ix, val]) => [100 + ix * 80, 40 - val / 100],
}});
if (negPendGroup.children[0].shape.y < 40) {{
  throw new Error('all-negative pending box should sit below zero line');
}}
C.funnelCompare(makeNode('div'), {{
  rows: [
    {{ label: '订货', value: 100 }},
    {{ label: '签收', value: null, pending: true }},
  ],
}});
const funnelAxisTick = calls[8].opt.xAxis.axisLabel.formatter(50);
if (funnelAxisTick !== '50') {{
  throw new Error('funnelCompare xAxis tick should be 50, got ' + funnelAxisTick);
}}
if (calls.length !== 9) throw new Error('expected 9 ECharts mounts, got ' + calls.length);
C.disposeAll();
if (disposed !== 9) throw new Error('expected 9 disposes, got ' + disposed);
console.log('ECHARTS_HYBRID_OK');
"""
    proc = subprocess.run([node, "-e", js_script], capture_output=True, text=True)
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "ECHARTS_HYBRID_OK" in proc.stdout

    # N3-P1-1 回归：真实运行 app.js loadActiveTab catch 分支，验证错误渲染与竞态守卫
    app_test_js = f"""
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
    listeners: {{}},
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); }},
      remove(c) {{ this._set.delete(c); }},
      toggle(c, force) {{
        if (force === true) {{ this._set.add(c); return true; }}
        if (force === false) {{ this._set.delete(c); return false; }}
        if (this._set.has(c)) {{ this._set.delete(c); return false; }}
        this._set.add(c); return true;
      }},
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
let callNo = 0;
let rejectStale = null;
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
            tenant_source: '合成演示',
            user_id: 'u1',
            role: 'boss',
            coverage: {{
              history_days: 30, latest_business_date: '2026-10-31', quarantine_pending_rows: 0,
            }},
            filters: {{
              default_period_start: '2026-10-01',
              default_period_end: '2026-11-01',
              months: [],
              dimensions: [],
              warehouses: [],
              categories: [],
              skus: [],
            }},
            tabs: [{{ id: 'overview', title: '总览', status: 'ready' }}],
          }});
        }}
        callNo += 1;
        if (callNo === 1) {{
          return Promise.reject(new Error('模拟后端 500 故障'));
        }}
        if (callNo === 2) {{
          return new Promise((_, rej) => {{ rejectStale = () => rej(new Error('过期请求失败')); }});
        }}
        return Promise.resolve({{
          availability: {{ status: 'ready', missing_items: [] }},
          disclosure: {{ period_start: '2026-10-01', period_end: '2026-11-01', missing_items: [] }},
          data: {{
            verdict: '最新请求正常渲染',
            kpi: {{}},
            distribution_summary: {{}},
            lifecycle_summary: {{}},
            modules: [],
            route_distribution: [],
            alerts: [],
          }},
        }});
      }},
    }},
    SMBCharts: {{
      disposeAll() {{}},
      fmtYuan: (v) => (v == null ? '待核' : String(v)),
      fmtShortYuan: (v) => (v == null ? '待核' : String(v)),
      fmtPct: (v) => (v == null ? '待核' : String(v)),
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
vm.runInContext(fs.readFileSync({json.dumps(str(cockpit_dir / "api.js"))}, 'utf8'), sandbox);
Object.assign(sandbox.window.SMBAPI, networkMocks);
vm.runInContext(fs.readFileSync({json.dumps(str(cockpit_dir / "app.js"))}, 'utf8'), sandbox);
(async () => {{
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));
  const errHtml = els['ck-main'].innerHTML;
  if (!errHtml.includes('无法加载「总览」') || !errHtml.includes('模拟后端 500 故障')) {{
    throw new Error('active load error was swallowed: ' + errHtml);
  }}
  // 触发过期失败请求(call 2)后立刻触发新成功请求(call 3)，再让 call 2 失败 -> 不得覆盖最新视图
  els['btn-apply'].listeners.click[0]();
  els['btn-apply'].listeners.click[0]();
  await new Promise((r) => setTimeout(r, 20));
  rejectStale();
  await new Promise((r) => setTimeout(r, 20));
  const finalHtml = els['ck-main'].innerHTML;
  if (!finalHtml.includes('最新请求正常渲染') || finalHtml.includes('过期请求失败')) {{
    throw new Error('stale rejection overwrote active view: ' + finalHtml);
  }}
  console.log('APP_CATCH_GUARD_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc_app = subprocess.run([node, "-e", app_test_js], capture_output=True, text=True)
    assert proc_app.returncode == 0, f"stderr={proc_app.stderr} stdout={proc_app.stdout}"
    assert "APP_CATCH_GUARD_OK" in proc_app.stdout
