"""WO-48 移动端前端静态安全守卫与核心渲染行为单测（含 Opus 5.5 审计闭环回归）。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_STATIC_COCKPIT = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "shangmao"
    / "api"
    / "static"
    / "cockpit"
)
_MOBILE_DIR = _STATIC_COCKPIT / "mobile"
_MOBILE_JS_FILES = (
    "mobile_ui.js",
    "mobile_charts.js",
    "mobile_views.js",
    "mobile_modules.js",
    "mobile_app.js",
)


def test_wo48_mobile_js_strict_zero_innerhtml_xss_and_no_upload() -> None:
    """全部移动端新建 JS 必须 100% 纯 DOM API，严禁 innerHTML / eval / srcdoc / 网页传表。"""
    forbidden_patterns = (
        (r"\.innerHTML\b", "禁止在移动端 JS 中使用 innerHTML"),
        (r"\.outerHTML\b", "禁止使用 outerHTML"),
        (r"\binsertAdjacentHTML\b", "禁止使用 insertAdjacentHTML"),
        (r"\bsrcdoc\b", "禁止使用 iframe srcdoc"),
        (r"\beval\s*\(", "禁止使用 eval"),
        (r"\bnew\s+Function\s*\(", "禁止使用 new Function"),
        (r"\bdocument\.write\s*\(", "禁止使用 document.write"),
        (r"javascript:", "禁止 javascript: 伪协议"),
        (r"\blocation\.href\s*=", "禁止直接拼接跳转 location.href"),
        (r"\blocation\.(?:assign|replace)\s*\(", "禁止脚本直接跳转 location"),
        (r"\bon(?:click|error|load|mouseover)\s*=", "禁止拼接内联事件属性"),
        (r'type\s*=\s*["\']file["\']', "移动端严禁网页上传 Excel（必须走 WorkBuddy 路径）"),
        (
            r"barValue\s*==\s*null\s*\?\s*0\b",
            "禁止将 barValue==null（待核）兜底画成 0（违反待核≠0红线）",
        ),
    )
    for fname in _MOBILE_JS_FILES:
        src = (_MOBILE_DIR / fname).read_text(encoding="utf-8")
        for pat, msg in forbidden_patterns:
            assert not re.search(pat, src, flags=re.IGNORECASE), f"{fname} 违规：{msg}"


def test_wo48_mobile_html_zero_cdn_script_order_and_viewport() -> None:
    html = (_MOBILE_DIR / "index.html").read_text(encoding="utf-8")
    assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', html, flags=re.IGNORECASE)
    assert "viewport-fit=cover" in html
    assert not re.search(r'type\s*=\s*["\']file["\']', html, flags=re.IGNORECASE)
    order = [
        "/static/cockpit/echarts.min.js",
        "/static/cockpit/api.js",
        "/static/cockpit/mobile/mobile_ui.js",
        "/static/cockpit/mobile/mobile_charts.js",
        "/static/cockpit/mobile/mobile_views.js",
        "/static/cockpit/mobile/mobile_modules.js",
        "/static/cockpit/mobile/mobile_app.js",
    ]
    positions = [html.index(src) for src in order]
    assert positions == sorted(positions), "mobile/index.html 脚本加载顺序错误"

    # 校验电脑版温和切换手机版横幅存在且无外链
    desktop_html = (_STATIC_COCKPIT / "index.html").read_text(encoding="utf-8")
    assert 'id="ck-mobile-banner"' in desktop_html
    assert 'id="btn-goto-mobile"' in desktop_html
    assert "/cockpit/m" in desktop_html
    assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', desktop_html, flags=re.IGNORECASE)


def test_wo48_all_mobile_js_pass_node_syntax_check() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("本机未安装 node，跳过语法检查")
    for fname in _MOBILE_JS_FILES:
        res = subprocess.run(
            [node, "--check", str(_MOBILE_DIR / fname)],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"{fname} JS 语法错误:\n{res.stderr}"


def test_wo48_mobile_css_zero_external_urls() -> None:
    css = (_MOBILE_DIR / "mobile.css").read_text(encoding="utf-8")
    assert not re.search(r"url\s*\(\s*[\"']?https?://", css, flags=re.IGNORECASE)
    assert "@import" not in css


def test_wo48_mobile_js_runtime_p1_p2_regressions_in_node() -> None:
    """Node 沙盒回归：barLine 待核≠0、周标签 W44、人效姓名关联、热力单位、路径安全与空象限兜底。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("本机未安装 node，跳过前端运行时回归测试")

    script = f"""
    const fs = require('fs');
    const vm = require('vm');

    function makeNode(tag) {{
      const node = {{
        tagName: String(tag || 'DIV').toUpperCase(),
        className: '',
        id: '',
        textContent: '',
        title: '',
        type: '',
        style: {{}},
        dataset: {{}},
        children: [],
        listeners: {{}},
        attributes: {{}},
        classList: {{
          _set: new Set(),
          add(c) {{ this._set.add(c); }},
          remove(c) {{ this._set.delete(c); }},
          toggle(c, f) {{
            const on = f === undefined ? !this._set.has(c) : Boolean(f);
            if (on) this._set.add(c); else this._set.delete(c);
          }},
          contains(c) {{ return this._set.has(c); }},
        }},
        appendChild(ch) {{
          if (!ch) return ch;
          if (ch.tagName === 'FRAGMENT') {{
            ch.children.forEach((c) => this.children.push(c));
          }} else {{
            this.children.push(ch);
          }}
          return ch;
        }},
        replaceChildren(...args) {{
          this.children = [];
          args.forEach((a) => this.appendChild(a));
        }},
        insertBefore(ch) {{ this.children.unshift(ch); return ch; }},
        setAttribute(k, v) {{ this.attributes[k] = String(v); }},
        addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
        contains(other) {{
          if (other === this) return true;
          return this.children.some(
            (c) => c && typeof c.contains === 'function' && c.contains(other)
          );
        }},
        querySelector() {{ return null; }},
        querySelectorAll() {{ return []; }},
      }};
      return node;
    }}

    function collectTexts(node, out = []) {{
      if (!node) return out;
      if (node.textContent) out.push(String(node.textContent));
      (node.children || []).forEach((c) => collectTexts(c, out));
      return out;
    }}

    const echartCalls = [];
    const sandbox = {{
      console,
      URL,
      URLSearchParams,
      setTimeout,
      clearTimeout,
      document: {{
        createElement: (tag) => makeNode(tag),
        createTextNode: (txt) => ({{ tagName: '#TEXT', textContent: String(txt), children: [] }}),
        createDocumentFragment: () => makeNode('FRAGMENT'),
        getElementById: () => null,
        querySelectorAll: () => [],
        addEventListener: () => {{}},
        body: makeNode('BODY'),
      }},
      window: {{
        location: {{ origin: 'http://127.0.0.1:19381', search: '?demo=1&local=1' }},
        addEventListener: () => {{}},
        echarts: {{
          init(el) {{
            return {{
              setOption(opt) {{ echartCalls.push({{ el, opt }}); }},
              resize() {{}},
              dispose() {{}},
              isDisposed() {{ return false; }},
            }};
          }},
        }},
      }},
    }};
    sandbox.window.window = sandbox.window;
    sandbox.window.document = sandbox.document;
    sandbox.window.URL = URL;
    sandbox.window.URLSearchParams = URLSearchParams;
    vm.createContext(sandbox);

    for (const p of [
      {json.dumps(str(_STATIC_COCKPIT / "api.js"))},
      {json.dumps(str(_MOBILE_DIR / "mobile_ui.js"))},
      {json.dumps(str(_MOBILE_DIR / "mobile_charts.js"))},
      {json.dumps(str(_MOBILE_DIR / "mobile_views.js"))},
    ]) {{
      vm.runInContext(fs.readFileSync(p, 'utf8'), sandbox);
    }}

    const UI = sandbox.window.SMBMobileUI;
    const MC = sandbox.window.SMBMobileCharts;
    const Views = sandbox.window.SMBMobileViews;
    const API = sandbox.window.SMBAPI;

    // 1. P2-13: buildSwitchUrl 保留白名单参数
    if (API.buildSwitchUrl('/cockpit') !== '/cockpit?demo=1&local=1') {{
      throw new Error('buildSwitchUrl failed: ' + API.buildSwitchUrl('/cockpit'));
    }}

    // 2. P2-5: isSafeInternalPath 拒绝反斜杠、编码反斜杠、协议相对与外域
    const badUrls = [
      '//evil.com/x',
      '/\\\\evil.com/x',
      '/%5cevil.com/x',
      'https://evil.com/x',
      'javascript:alert(1)',
      '',
    ];
    for (const bad of badUrls) {{
      if (UI.isSafeInternalPath(bad)) {{
        throw new Error('isSafeInternalPath wrongly accepted: ' + bad);
      }}
    }}
    const goodUrls = [
      '/d?doc=SO-1&sig=abc',
      '/api/workbench/detail-link?doc_ref=sales_order:1',
    ];
    for (const good of goodUrls) {{
      if (!UI.isSafeInternalPath(good)) {{
        throw new Error('isSafeInternalPath wrongly rejected: ' + good);
      }}
    }}

    // 3. P1-1 & P1-2 & P2-2: barLine 保留 null（绝不画 0）、周标签缩写为 W44/W45、透传 lineUnit
    const blBox = makeNode('div');
    MC.barLine(blBox, {{
      rows: [
        {{ label: '2026-W44', fullLabel: '2026-W44', barValue: 120000, lineValue: 82.5 }},
        {{ label: '2026-W45', fullLabel: '2026-W45', barValue: null, lineValue: 45.0 }},
      ],
      barName: '日均净销售',
      lineName: '铺货率',
      lineUnit: 'pct',
    }});
    const blOpt = echartCalls[echartCalls.length - 1].opt;
    if (blOpt.series[0].data[1] !== null) {{
      throw new Error('P1-1 regression: null barValue was coerced to ' + blOpt.series[0].data[1]);
    }}
    if (!blOpt.series[0].markPoint || blOpt.series[0].markPoint.data.length !== 1) {{
      throw new Error('P1-1 regression: missing 待核 markPoint for null barValue');
    }}
    if (JSON.stringify(blOpt.xAxis.data) !== JSON.stringify(['W44', 'W45'])) {{
      throw new Error('P1-2 regression: week labels bad: ' + JSON.stringify(blOpt.xAxis.data));
    }}
    const tipDom = blOpt.tooltip.formatter([{{ dataIndex: 1 }}]);
    const tipTxt = collectTexts(tipDom).join(' ');
    if (!tipTxt.includes('2026-W45') || !tipTxt.includes('待核') || !tipTxt.includes('45.0%')) {{
      throw new Error('P2-2/P1-1 tooltip regression: ' + tipTxt);
    }}

    // 4. P2-1 & P2-11: heatmapCard 周表头显示 W44（非 6-W44），unit='count' 不按元换算
    const hmBox = makeNode('div');
    MC.heatmapCard(hmBox, {{
      cols: ['2026-W44', '2026-W45'],
      rows: [{{ name: '北区', values: [35, null] }}],
      unit: 'count',
    }});
    const hmTxt = collectTexts(hmBox).join(' | ');
    if (!hmTxt.includes('W44') || hmTxt.includes('6-W44')) {{
      throw new Error('P2-11 regression: heatmap header wrong: ' + hmTxt);
    }}
    if (!hmTxt.includes('35') || hmTxt.includes('¥')) {{
      throw new Error('P2-1 regression: heatmap unit=count rendered wrong: ' + hmTxt);
    }}

    // 5. P2-4: quadrantSection 空 quadLabels 数组退回默认四象限，不吞成待核
    const qBox = makeNode('div');
    MC.quadrantSection(qBox, {{
      rows: [{{ label: '门店A', x: 1000, y: 5, size: 3, quadrant: '明星核心' }}],
      quadLabels: [],
    }});
    const qTxt = collectTexts(qBox).join(' | ');
    if (!qTxt.includes('明星核心') || qTxt.includes('待核 / 边界')) {{
      throw new Error('P2-4 regression: empty quadLabels swallowed quadrant: ' + qTxt);
    }}

    // 6. P1-3: renderEfficiency 团队视图 ranking 仅含 rep_user_id 时须映射姓名
    const effBox = makeNode('div');
    Views.renderEfficiency(effBox, {{
      availability: {{ status: 'ready' }},
      data: {{
        scope: 'team',
        team_kpi: {{
          active_rep_count: 1,
          total_managed_terminals: 10,
          total_ordered_terminals: 8,
          team_order_rate_pct: 80,
        }},
        ranking: [{{ rep_user_id: 'u-rep-99', net_sales_cents: 500000 }}],
        rep_rows: [{{
          rep_user_id: 'u-rep-99',
          rep_name: '王建国',
          managed_terminals: 10,
          ordered_terminals: 8,
          order_rate_pct: 80,
          net_sales_cents: 500000,
          avg_store_output_cents: 62500,
          new_stores: 1,
          active_stores: 7,
          silent_stores: 2,
          churn_risk_stores: 0,
          active_skus: 12,
          return_rate_pct: 0,
        }}],
        quadrant: {{ items: [], x_median: 0, y_median: 0 }},
        week_labels: [],
        weekly_matrix: [],
      }},
    }});
    const effTxt = collectTexts(effBox).join(' | ');
    if (!effTxt.includes('王建国') || effTxt.includes('u-rep-99')) {{
      throw new Error('P1-3 regression: efficiency ranking leaked raw rep_user_id: ' + effTxt);
    }}

    console.log('MOBILE_NODE_RUNTIME_REGRESSIONS_OK');
    """
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "MOBILE_NODE_RUNTIME_REGRESSIONS_OK" in proc.stdout
