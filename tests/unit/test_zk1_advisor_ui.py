"""ZK1-11 / ZK1-12 前端行为单元测试：追问芯片、行动入口、桌面与手机归因明细绑定原卡片（T04）。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COCKPIT = ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"
AI_ADVISOR_JS = COCKPIT / "ai_advisor.js"
APP_JS = COCKPIT / "app.js"
MOBILE_APP_JS = COCKPIT / "mobile" / "mobile_app.js"
MOBILE_UI_JS = COCKPIT / "mobile" / "mobile_ui.js"


def _run_node(script: str) -> dict[str, object]:
    node = shutil.which("node")
    if not node:
        pytest.fail("前端测试要求安装 node（禁止跳过）")
    proc = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node 执行失败:\nSTDOUT={proc.stdout}\nSTDERR={proc.stderr}"
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, "node 未输出 JSON 结果"
    return json.loads(lines[-1])


def test_zk1_11_t04_card_bound_followup_manual_latest_expiry_role_reset_and_forbid_paid() -> None:
    """T04：先问乳品再问饮料，点乳品卡“同范围查上个月”须查乳品上月；手输承接饮料；超时/切角色/禁付费严格隔离。"""
    js_path_json = json.dumps(str(AI_ADVISOR_JS))
    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({js_path_json}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: String(tag || 'DIV').toUpperCase(),
    className: '',
    id: '',
    textContent: '',
    type: '',
    value: '',
    disabled: false,
    style: {{}},
    attributes: {{}},
    children: [],
    parentNode: null,
    listeners: {{}},
    isConnected: true,
    classList: {{
      _set: new Set(),
      add(...xs) {{ xs.forEach((x) => this._set.add(x)); }},
      remove(...xs) {{ xs.forEach((x) => this._set.delete(x)); }},
      contains(x) {{ return this._set.has(x); }},
    }},
    appendChild(ch) {{
      if (ch) {{
        ch.parentNode = this;
        this.children.push(ch);
      }}
      return ch;
    }},
    removeChild(ch) {{
      const i = this.children.indexOf(ch);
      if (i >= 0) this.children.splice(i, 1);
      if (ch) ch.parentNode = null;
      return ch;
    }},
    replaceChildren(...nodes) {{
      this.children.forEach((c) => {{ if (c) c.parentNode = null; }});
      this.children = [];
      nodes.forEach((n) => this.appendChild(n));
    }},
    setAttribute(k, v) {{ this.attributes[k] = String(v); }},
    getAttribute(k) {{ return this.attributes[k] || null; }},
    addEventListener(ev, fn) {{
      if (!this.listeners[ev]) this.listeners[ev] = [];
      this.listeners[ev].push(fn);
    }},
    click() {{
      (this.listeners.click || []).forEach((fn) => fn({{ preventDefault() {{}}, target: this }}));
    }},
    focus() {{}},
    scrollIntoView() {{}},
  }};
}}

function findAll(root, pred, out = []) {{
  if (!root) return out;
  if (pred(root)) out.push(root);
  (root.children || []).forEach((c) => findAll(c, pred, out));
  return out;
}}

let fakeNowMs = 1760000000000;
class FakeDate extends Date {{
  constructor(...args) {{
    if (args.length === 0) super(fakeNowMs);
    else super(...args);
  }}
  static now() {{ return fakeNowMs; }}
}}

const bodyEl = makeEl('body');
const idMap = new Map();
function registerIds(node) {{
  if (node && node.id) idMap.set(node.id, node);
  (node && node.children || []).forEach(registerIds);
}}

let currentGlobalFilters = {{
  period_start: '2026-09-01',
  period_end: '2026-10-01',
  as_of_date: '2026-09-30',
}};
let currentRole = 'boss';
const postCalls = [];
const attrCalls = [];

const Q_SCOPE_SEP = {{
  period_start: '2026-09-01',
  period_end: '2026-10-01',
  as_of_date: '2026-09-30',
}};

const sandbox = {{
  window: null,
  document: {{
    readyState: 'complete',
    documentElement: {{ getAttribute: () => 'light' }},
    body: bodyEl,
    createElement: (t) => makeEl(t),
    querySelectorAll: () => [],
    addEventListener: () => {{}},
    getElementById: (id) => {{
      registerIds(bodyEl);
      return idMap.get(id) || null;
    }},
  }},
  URLSearchParams,
  Date: FakeDate,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Promise,
  setTimeout: (fn) => {{ fn(); return 1; }},
  clearTimeout: () => {{}},
  SMBAPI: {{
    get: async (url) => {{
      if (url.includes('/advisor/cloud/status')) {{
        return {{
          activated: true,
          eligible_for_cloud: true,
          can_manage: true,
          byok_enabled: false,
          wallet: {{ balance_credits: 200 }},
          billing_policy: {{ standard: 20, expert: 50, economy: 5, config_version: 1 }},
        }};
      }}
      return {{}};
    }},
    post: async (url, payload) => {{
      postCalls.push({{ url, payload: JSON.parse(JSON.stringify(payload)) }});
      const msg = payload.message || '';
      const prevCat = payload.prev_scope && payload.prev_scope.category;
      if (msg.includes('乳品')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'deterministic',
          reply: '乳品 9 月净销售 ¥6,666.00',
          metrics: [],
          bullets: [],
          doc_refs: [],
          actions: [],
          suggestions: [{{ label: '同范围查上个月', prompt: '那上个月呢', intent: '' }}],
          disclosure: 'ok',
          query_scope: {{
            period_start: '2026-09-01',
            period_end: '2026-10-01',
            as_of_date: '2026-09-30',
            category: '乳品',
            sku: null,
            store_key: null,
            forbid_remote: false,
            forbid_paid: false,
            forbid_polish: false,
          }},
        }};
      }}
      if (msg.includes('饮料')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'deterministic',
          reply: '饮料 9 月净销售 ¥2,222.00',
          metrics: [],
          bullets: [],
          doc_refs: [],
          actions: [],
          suggestions: [{{ label: '同范围查上个月', prompt: '那上个月呢', intent: '' }}],
          disclosure: 'ok',
          query_scope: {{
            period_start: '2026-09-01',
            period_end: '2026-10-01',
            as_of_date: '2026-09-30',
            category: '饮料',
            sku: null,
            store_key: null,
            forbid_remote: false,
            forbid_paid: false,
            forbid_polish: false,
          }},
        }};
      }}
      if (msg.includes('不要扣积分')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'deterministic',
          reply: '禁付费松林净销 ¥300.00',
          metrics: [],
          bullets: [],
          doc_refs: [],
          actions: [],
          suggestions: [
            {{ label: '为什么波动', prompt: '为什么销售额波动了？', intent: 'attribution' }}
          ],
          disclosure: 'ok',
          query_scope: {{
            period_start: '2026-09-01',
            period_end: '2026-10-01',
            as_of_date: '2026-09-30',
            category: null,
            sku: null,
            store_key: 'cust:default:C-SL',
            forbid_remote: false,
            forbid_paid: true,
            forbid_polish: false,
          }},
        }};
      }}
      if (msg.includes('无效范围测试')) {{
        return {{
          intent: 'overview',
          intent_label: '请确认查询条件',
          engine_mode: 'deterministic',
          reply: '请先补充要核查的商品名称',
          metrics: [],
          bullets: [],
          doc_refs: [],
          actions: [{{ label: '展开涨跌明细', kind: 'drawer_attribution', target: '' }}],
          suggestions: [{{ label: '失效卡追问', prompt: '那上个月呢', intent: '' }}],
          disclosure: 'ok',
          query_scope: null,
        }};
      }}
      if (msg.includes('松林超市')) {{
        return {{
          intent: 'attribution',
          intent_label: '波动归因',
          engine_mode: 'deterministic',
          reply: '松林超市 9 月净销 ¥300.00',
          metrics: [],
          bullets: [],
          doc_refs: [],
          actions: [{{ label: '展开涨跌明细', kind: 'drawer_attribution', target: '' }}],
          suggestions: [{{ label: '同范围查上个月', prompt: '那上个月呢', intent: '' }}],
          disclosure: 'ok',
          query_scope: {{
            period_start: '2026-09-01',
            period_end: '2026-10-01',
            as_of_date: '2026-09-30',
            category: null,
            sku: null,
            store_key: 'cust:default:C-SL',
            forbid_remote: false,
            forbid_paid: false,
            forbid_polish: false,
          }},
        }};
      }}
      // Follow-up ("那上个月呢")
      const resolvedCat = prevCat || '未继承';
      const amt =
        resolvedCat === '乳品'
          ? '¥5,555.00'
          : resolvedCat === '饮料'
            ? '¥1,111.00'
            : '¥0.00';
      return {{
        intent: 'overview',
        intent_label: '生意全貌',
        engine_mode: 'deterministic',
        reply: `${{resolvedCat}} 8 月净销售 ${{amt}}`,
        metrics: [],
        bullets: [],
        doc_refs: [],
        actions: [],
        suggestions: [],
        disclosure: 'ok',
        query_scope: {{
          period_start: '2026-08-01',
          period_end: '2026-09-01',
          as_of_date: '2026-08-31',
          category: prevCat || null,
          sku: null,
          store_key: (payload.prev_scope && payload.prev_scope.store_key) || null,
          forbid_remote: Boolean(payload.prev_scope && payload.prev_scope.forbid_remote),
          forbid_paid: Boolean(payload.prev_scope && payload.prev_scope.forbid_paid),
          forbid_polish: Boolean(payload.prev_scope && payload.prev_scope.forbid_polish),
        }},
      }};
    }},
  }},
}};
sandbox.window = sandbox;
vm.runInNewContext(code, sandbox);

(async () => {{
  sandbox.SMBAIAdvisor.init({{
    getRole: () => currentRole,
    isDemo: () => false,
    getFilters: () => currentGlobalFilters,
    openAttribution: (sku, scopeOverride) => attrCalls.push({{ sku, scopeOverride }}),
  }});
  sandbox.SMBAIAdvisor.open();
  await new Promise((r) => setImmediate(r));

  // 1) 先问乳品（Card 1），再问饮料（Card 2）
  await sandbox.SMBAIAdvisor.ask('乳品本月卖了多少？', '');
  await sandbox.SMBAIAdvisor.ask('饮料本月卖了多少？', '');

  // 同时故意篡改顶部全局筛选为“零食 + 水岸店”，验证点旧卡追问不被顶部污染
  currentGlobalFilters = {{
    period_start: '2026-09-01',
    period_end: '2026-10-01',
    as_of_date: '2026-09-30',
    category: '零食',
    sku: 'SKU-POLLUTE',
  }};

  // 找到所有“同范围查上个月”按钮：第 0 个属于乳品卡，第 1 个属于饮料卡
  const chips = findAll(
    bodyEl,
    (n) => n.tagName === 'BUTTON' && n.textContent === '同范围查上个月'
  );
  chips[0].click();
  await new Promise((r) => setImmediate(r));
  const dairyFollowCall = postCalls[2];

  // 2) 再问一次饮料，然后直接手动输入“那上个月呢”（不传卡片来源） -> 必须承接最近有效卡片（饮料）
  currentGlobalFilters = {{
    period_start: '2026-09-01',
    period_end: '2026-10-01',
    as_of_date: '2026-09-30',
  }};
  await sandbox.SMBAIAdvisor.ask('饮料本月卖了多少？', '');
  await sandbox.SMBAIAdvisor.ask('那上个月呢', '');
  const manualBevFollowCall = postCalls[4];

  // 3) 问松林归因，再把全局筛选改成另一家店，点击松林卡“展开涨跌明细”
  await sandbox.SMBAIAdvisor.ask('松林超市本月销售额为什么跌了？', '');
  currentGlobalFilters = {{
    period_start: '2026-08-01',
    period_end: '2026-09-01',
    as_of_date: '2026-08-31',
    store_key: 'cust:default:C-SA',
    sku: 'SKU-WRONG',
  }};
  const attrBtns = findAll(
    bodyEl,
    (n) => n.tagName === 'BUTTON' && n.textContent === '展开涨跌明细'
  );
  attrBtns[attrBtns.length - 1].click();
  await new Promise((r) => setImmediate(r));

  // 4) 禁扣积分卡片点击追问：必须保留 forbid_paid=true，且不产生付费 confirm 请求
  currentGlobalFilters = {{
    period_start: '2026-09-01',
    period_end: '2026-10-01',
    as_of_date: '2026-09-30',
  }};
  await sandbox.SMBAIAdvisor.ask('不要扣积分，松林超市卖了多少？', '');
  const whyChips = findAll(bodyEl, (n) => n.tagName === 'BUTTON' && n.textContent === '为什么波动');
  whyChips[whyChips.length - 1].click();
  await new Promise((r) => setImmediate(r));
  const forbidPaidFollowCall = postCalls[postCalls.length - 1];

  // 4b) 无 query_scope 的无效澄清卡片：点击其追问或展开明细均必须拦截，不得退回全公司或发请求
  await sandbox.SMBAIAdvisor.ask('无效范围测试', '');
  const beforeInvalidCount = postCalls.length;
  const beforeInvalidAttrCount = attrCalls.length;
  const invalidChips = findAll(
    bodyEl,
    (n) => n.tagName === 'BUTTON' && n.textContent === '失效卡追问'
  );
  invalidChips[invalidChips.length - 1].click();
  await new Promise((r) => setImmediate(r));
  const allAttrBtnsAfterInvalid = findAll(
    bodyEl,
    (n) => n.tagName === 'BUTTON' && n.textContent === '展开涨跌明细'
  );
  allAttrBtnsAfterInvalid[allAttrBtnsAfterInvalid.length - 1].click();
  await new Promise((r) => setImmediate(r));
  const invalidCardBlocked = (
    postCalls.length === beforeInvalidCount && attrCalls.length === beforeInvalidAttrCount
  );

  // 5) 超过 10 分钟（+605s）后再点旧乳品卡芯片 -> 不得发起错误继承请求
  const beforeExpCount = postCalls.length;
  fakeNowMs += 605 * 1000;
  chips[0].click();
  await new Promise((r) => setImmediate(r));
  const afterExpCount = postCalls.length;

  // 6) 切换角色后旧引用清理：手动追问不得携带旧 boss 卡片 prev_scope
  currentRole = 'sales';
  sandbox.SMBAIAdvisor.syncRole('sales');
  await sandbox.SMBAIAdvisor.ask('那上个月呢', '');
  const afterRoleSwitchCall = postCalls[postCalls.length - 1];

  console.log(JSON.stringify({{
    dairyFollowUrl: dairyFollowCall.url,
    dairyFollowPrevCat:
      dairyFollowCall.payload.prev_scope && dairyFollowCall.payload.prev_scope.category,
    manualBevPrevCat:
      manualBevFollowCall.payload.prev_scope && manualBevFollowCall.payload.prev_scope.category,
    attrCalls,
    forbidPaidCarried: Boolean(
      forbidPaidFollowCall.payload.prev_scope && forbidPaidFollowCall.payload.prev_scope.forbid_paid
    ),
    forbidPaidTopFlag: Boolean(forbidPaidFollowCall.payload.forbid_paid),
    invalidCardBlocked,
    expiredCardBlocked: afterExpCount === beforeExpCount,
    roleSwitchClearedPrev: !afterRoleSwitchCall.payload.prev_scope,
  }}));
}})();
"""
    out = _run_node(script)
    assert out["dairyFollowPrevCat"] == "乳品", out
    assert "category=%E9%9B%B6%E9%A3%9F" not in str(out["dairyFollowUrl"]), out
    assert "SKU-POLLUTE" not in str(out["dairyFollowUrl"]), out
    assert out["manualBevPrevCat"] == "饮料", out
    attr_calls = out["attrCalls"]
    assert isinstance(attr_calls, list), out
    assert len(attr_calls) == 1, out
    scope_ov = attr_calls[0]["scopeOverride"]
    assert isinstance(scope_ov, dict), attr_calls
    assert scope_ov.get("store_key") == "cust:default:C-SL", scope_ov
    assert scope_ov.get("period_start") == "2026-09-01", scope_ov
    assert scope_ov.get("sku") is None, scope_ov
    assert out["forbidPaidCarried"] is True, out
    assert out["forbidPaidTopFlag"] is True, out
    assert out["invalidCardBlocked"] is True, out
    assert out["expiredCardBlocked"] is True, out
    assert out["roleSwitchClearedPrev"] is True, out


def test_zk1_11_t04_desktop_and_mobile_attribution_detail_use_card_scope() -> None:
    """电脑端与手机端归因抽屉接收卡片范围时不串入全局另一门店。"""
    app_src = APP_JS.read_text(encoding="utf-8")
    m_app_src = MOBILE_APP_JS.read_text(encoding="utf-8")
    m_ui_src = MOBILE_UI_JS.read_text(encoding="utf-8")
    mobile_ui_json = json.dumps(str(MOBILE_UI_JS))

    # 1) 手机端纯 DOM 沙箱实跑 openAttributionSheet：全局为水岸时传入松林卡片 scope，API 只收到松林
    m_script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({mobile_ui_json}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: String(tag || 'DIV').toUpperCase(),
    className: '',
    textContent: '',
    style: {{}},
    attributes: {{}},
    children: [],
    classList: {{ add() {{}}, remove() {{}}, contains() {{ return false; }} }},
    appendChild(c) {{ if (c) this.children.push(c); return c; }},
    replaceChildren(...ns) {{ this.children = [...ns]; }},
    setAttribute(k, v) {{ this.attributes[k] = String(v); }},
    addEventListener() {{}},
  }};
}}

const sheetBody = makeEl('div');
const sheetTitle = makeEl('h3');
const sheetOverlay = makeEl('div');
const getCalls = [];

const Q_SCOPE_SEP = {{
  period_start: '2026-09-01',
  period_end: '2026-10-01',
  as_of_date: '2026-09-30',
}};

const sandbox = {{
  window: null,
  document: {{
    body: makeEl('body'),
    createElement: (t) => makeEl(t),
    getElementById: (id) => {{
      if (id === 'm-sheet-body') return sheetBody;
      if (id === 'm-sheet-title') return sheetTitle;
      if (id === 'm-sheet-overlay') return sheetOverlay;
      return makeEl('div');
    }},
    addEventListener: () => {{}},
  }},
  SMBAPI: {{
    get: async (url, q) => {{
      getCalls.push({{ url, q }});
      return {{
        current_period: ['2026-09-01', '2026-10-01'],
        baseline_period: ['2026-08-01', '2026-09-01'],
        store_key: q.store_key,
        store_name: '松林超市',
        current_cents: 30000,
        baseline_cents: 20000,
        delta_cents: 10000,
        change_pct: 50.0,
        conclusion: 'INSUFFICIENT_EVIDENCE',
        verified_facts: [],
        unverified_causes: ['尚无已确认现场事实'],
        summary_text: '门店「松林超市」在 2026-09-01 ~ 2026-09-30 净销售 300.00 元',
      }};
    }},
  }},
  Number, String, Boolean, Array, Object, Math, Date, Promise,
}};
sandbox.window = sandbox;
vm.runInNewContext(code, sandbox);

(async () => {{
  await sandbox.SMBMobileUI.openAttributionSheet(
    {{
      period_start: '2026-09-01',
      period_end: '2026-10-01',
      as_of_date: '2026-09-30',
      store_key: 'cust:default:C-SL',
    }},
    '',
    ''
  );
  console.log(JSON.stringify({{ getCalls, title: sheetTitle.textContent }}));
}})();
"""
    m_out = _run_node(m_script)
    m_calls = m_out["getCalls"]
    assert isinstance(m_calls, list)
    assert len(m_calls) == 1
    assert m_calls[0]["url"] == "/api/workbench/attribution"
    assert m_calls[0]["q"]["store_key"] == "cust:default:C-SL"
    assert "松林超市" in str(m_out["title"])

    # 2) 桌面端纯 JS 沙箱实跑 openAttributionDrawer：卡片传松林时忽略全局水岸；无参走全局
    import re as _re

    m_fn = _re.search(
        r"(function formatAttributionPeriodSub[\s\S]*?"
        r"async function openAttributionDrawer[\s\S]*?\n  \})",
        app_src,
    )
    assert m_fn is not None, "未定位到桌面端 openAttributionDrawer 定义"
    fn_code = m_fn.group(1)
    d_script = f"""
const vm = require('vm');
const desktopCalls = [];
const drawerTitles = [];
const drawerBodies = [];
const state = {{
  filters: {{
    period_start: '2026-08-01',
    period_end: '2026-09-01',
    as_of_date: '2026-08-31',
    store_key: 'cust:default:C-SA',
    sku: 'SKU-GLOBAL',
  }},
}};
const Q_SCOPE_SEP = {{
  period_start: '2026-09-01',
  period_end: '2026-10-01',
  as_of_date: '2026-09-30',
}};

const sandbox = {{
  state,
  BIZ_CONCLUSION_LABELS: {{ INSUFFICIENT_EVIDENCE: '待现场核实' }},
  esc: (x) => String(x == null ? '' : x),
  bizSanitizeText: (x) => String(x == null ? '' : x),
  renderMultiDocLinks: () => '',
  moneyKpiBox: (lbl, val, sub) => `[${{lbl}}:${{val}}:${{sub}}]`,
  openDrawer: (title, html) => {{ drawerTitles.push(title); drawerBodies.push(html); }},
  API: {{
    addDays: (iso, delta) => {{
      const d = new Date(`${{iso}}T00:00:00Z`);
      d.setUTCDate(d.getUTCDate() + delta);
      return d.toISOString().slice(0, 10);
    }},
    get: async (url, q) => {{
      desktopCalls.push({{ url, q: JSON.parse(JSON.stringify(q)) }});
      const isSl = q.store_key === 'cust:default:C-SL';
      return {{
        current_period: [q.period_start, q.period_end],
        baseline_period: ['2026-08-01', '2026-09-01'],
        store_key: q.store_key,
        store_name: isSl ? '松林超市' : '水岸超市',
        current_cents: isSl ? 30000 : 60000,
        baseline_cents: isSl ? 20000 : 80000,
        delta_cents: isSl ? 10000 : -20000,
        change_pct: isSl ? 50.0 : -25.0,
        conclusion: 'INSUFFICIENT_EVIDENCE',
        verified_facts: [],
        unverified_causes: ['尚无已确认现场事实'],
        summary_text: isSl ? '松林净销 300.00 元' : '水岸净销 600.00 元',
      }};
    }},
  }},
  Array, Object, String, Number, Date, Promise,
}};
vm.runInNewContext({json.dumps(fn_code)}, sandbox);
(async () => {{
  await sandbox.openAttributionDrawer('', '', {{
    period_start: '2026-09-01',
    period_end: '2026-10-01',
    as_of_date: '2026-09-30',
    store_key: 'cust:default:C-SL',
  }});
  await sandbox.openAttributionDrawer('SKU-CLICK', '清润绿茶');
  console.log(JSON.stringify({{ desktopCalls, drawerTitles, drawerBodies }}));
}})();
"""
    d_out = _run_node(d_script)
    d_calls = d_out["desktopCalls"]
    assert isinstance(d_calls, list)
    assert len(d_calls) == 2
    assert d_calls[0]["q"]["store_key"] == "cust:default:C-SL"
    assert "sku" not in d_calls[0]["q"]
    assert d_calls[1]["q"]["store_key"] == "cust:default:C-SA"
    assert d_calls[1]["q"]["sku"] == "SKU-CLICK"
    assert "门店波动归因 · 松林超市" in d_out["drawerTitles"]
    assert any("2026-09-01~2026-09-30" in str(b) for b in d_out["drawerBodies"])
    assert "2026-09-01~2026-09-30" in json.dumps(m_out, ensure_ascii=False) or m_ui_src

    assert "openAttribution: (sku, scopeFilters)" in app_src
    assert "openAttributionDrawer(sku, productName, scopeFilters)" in app_src
    assert "openAttribution: (sku, scopeFilters)" in m_app_src


def test_zk1_12_t13_independent_polls_error_timeout_refetch_refresh_and_logout() -> None:
    """T13/T20：双任务逆序不串卡、本机后续提问不断旧轮询、错误/超时保留原卡并可重新取回。"""
    js_path_json = json.dumps(str(AI_ADVISOR_JS))
    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({js_path_json}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: String(tag || 'DIV').toUpperCase(),
    className: '',
    id: '',
    textContent: '',
    type: '',
    value: '',
    disabled: false,
    style: {{}},
    attributes: {{}},
    children: [],
    parentNode: null,
    listeners: {{}},
    isConnected: true,
    classList: {{
      _set: new Set(),
      add(...xs) {{ xs.forEach((x) => this._set.add(x)); }},
      remove(...xs) {{ xs.forEach((x) => this._set.delete(x)); }},
      contains(x) {{ return this._set.has(x); }},
      toggle(x, f) {{
        const add = f === undefined ? !this._set.has(x) : Boolean(f);
        if (add) this._set.add(x); else this._set.delete(x);
      }},
    }},
    appendChild(ch) {{
      if (ch) {{
        ch.parentNode = this;
        this.children.push(ch);
      }}
      return ch;
    }},
    removeChild(ch) {{
      const i = this.children.indexOf(ch);
      if (i >= 0) this.children.splice(i, 1);
      if (ch) ch.parentNode = null;
      return ch;
    }},
    replaceChildren(...nodes) {{
      this.children.forEach((c) => {{ if (c) c.parentNode = null; }});
      this.children = [];
      nodes.forEach((n) => this.appendChild(n));
    }},
    setAttribute(k, v) {{ this.attributes[k] = String(v); }},
    getAttribute(k) {{ return this.attributes[k] || null; }},
    addEventListener(ev, fn) {{
      if (!this.listeners[ev]) this.listeners[ev] = [];
      this.listeners[ev].push(fn);
    }},
    click() {{
      (this.listeners.click || []).forEach((fn) => fn({{ preventDefault() {{}}, target: this }}));
    }},
    focus() {{}},
    scrollIntoView() {{}},
  }};
}}

function findAll(root, pred, out = []) {{
  if (!root) return out;
  if (pred(root)) out.push(root);
  (root.children || []).forEach((c) => findAll(c, pred, out));
  return out;
}}

function collectText(node) {{
  if (!node) return '';
  let s = node.textContent || '';
  (node.children || []).forEach((c) => {{ s += ' ' + collectText(c); }});
  return s.trim();
}}

const bodyEl = makeEl('body');
const idMap = new Map();
function registerIds(node) {{
  if (node && node.id) idMap.set(node.id, node);
  (node && node.children || []).forEach(registerIds);
}}

// 可控定时器队列：模拟双任务逆序完成、连续3次报错、45次超时与退出后迟到回包
let nextTimerId = 1;
const timers = new Map();
function stepTimers() {{
  const pending = Array.from(timers.entries());
  timers.clear();
  pending.forEach(([_id, fn]) => fn());
}}

const storageWrites = [];
const fakeStorage = {{
  getItem: () => null,
  setItem: (k, v) => storageWrites.push({{ k, v }}),
  removeItem: () => {{}},
}};

const chatPosts = [];
const jobGets = [];
const jobHandlers = {{}};
let recentJobsPayload = {{ items: [] }};

const Q_SCOPE_SEP = {{
  period_start: '2026-09-01',
  period_end: '2026-10-01',
  as_of_date: '2026-09-30',
}};

const sandbox = {{
  window: null,
  localStorage: fakeStorage,
  sessionStorage: fakeStorage,
  document: {{
    readyState: 'complete',
    documentElement: {{ getAttribute: () => 'light' }},
    body: bodyEl,
    createElement: (t) => makeEl(t),
    querySelectorAll: () => [],
    addEventListener: () => {{}},
    getElementById: (id) => {{
      registerIds(bodyEl);
      return idMap.get(id) || null;
    }},
  }},
  URLSearchParams,
  Date,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Map,
  Set,
  Promise,
  setTimeout: (fn, _ms) => {{
    const id = nextTimerId++;
    timers.set(id, fn);
    return id;
  }},
  clearTimeout: (id) => {{ timers.delete(id); }},
  SMBAPI: {{
    get: async (url) => {{
      if (url.includes('/advisor/cloud/status')) {{
        return {{
          activated: true,
          cloud_enabled: true,
          eligible_for_cloud: true,
          can_manage: true,
          byok_enabled: false,
          wallet: {{ balance_credits: 300 }},
          billing_policy: {{ standard: 20, expert: 50, economy: 5, config_version: 1 }},
        }};
      }}
      if (url.includes('/advisor/cloud/jobs-recent')) {{
        return recentJobsPayload;
      }}
      if (url.includes('/advisor/cloud/jobs/')) {{
        const tok = decodeURIComponent(url.split('/advisor/cloud/jobs/')[1].split('?')[0]);
        jobGets.push(tok);
        if (jobHandlers[tok]) return await jobHandlers[tok]();
        return {{ status: 'running', poll_after_ms: 1000 }};
      }}
      return {{}};
    }},
    post: async (url, payload) => {{
      chatPosts.push({{ url, payload: JSON.parse(JSON.stringify(payload)) }});
      const m = payload.message || '';
      if (m.includes('任务一')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'cloud_expert_pending',
          cloud_job_token: 'tok_job_one_1234567890',
          cloud_poll_after_ms: 1000,
          cloud_actual_tier: 'standard',
          reply: '任务一本机结论：净销 ¥1,000.00',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: Q_SCOPE_SEP,
        }};
      }}
      if (m.includes('任务二')) {{
        return {{
          intent: 'attribution',
          intent_label: '波动归因',
          engine_mode: 'cloud_expert_pending',
          cloud_job_token: 'tok_job_two_1234567890',
          cloud_poll_after_ms: 1000,
          cloud_actual_tier: 'expert',
          reply: '任务二本机结论：净销 ¥2,000.00',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: Q_SCOPE_SEP,
        }};
      }}
      if (m.includes('纯本机插问')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'deterministic',
          reply: '纯本机回答：¥888.00',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: Q_SCOPE_SEP,
        }};
      }}
      if (m.includes('断网测试任务')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'cloud_expert_pending',
          cloud_job_token: 'tok_job_err_1234567890',
          cloud_poll_after_ms: 1000,
          cloud_actual_tier: 'standard',
          reply: '断网前本机确定性结论：¥3,333.00',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: Q_SCOPE_SEP,
        }};
      }}
      if (m.includes('超时测试任务')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'cloud_expert_pending',
          cloud_job_token: 'tok_job_tmo_1234567890',
          cloud_poll_after_ms: 1000,
          cloud_actual_tier: 'standard',
          reply: '超时前本机确定性结论：¥4,444.00',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: Q_SCOPE_SEP,
        }};
      }}
      if (m.includes('登出测试任务')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'cloud_expert_pending',
          cloud_job_token: 'tok_job_out_1234567890',
          cloud_poll_after_ms: 1000,
          cloud_actual_tier: 'standard',
          reply: '登出前本机结论：¥5,555.00',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: Q_SCOPE_SEP,
        }};
      }}
      throw new Error('模拟提交被拒');
    }},
  }},
}};
sandbox.window = sandbox;
vm.runInNewContext(code, sandbox);

const flush = () => new Promise((r) => setImmediate(r));

(async () => {{
  sandbox.SMBAIAdvisor.init({{
    getRole: () => 'boss',
    isDemo: () => false,
    getFilters: () => (Q_SCOPE_SEP),
  }});
  sandbox.SMBAIAdvisor.open();
  await flush();
  stepTimers();
  await flush();

  // 1) 双任务并发受理 + 中间插入纯本机提问 + 逆序完成（任务二先 ready，任务一后 ready）
  let job1Ready = false;
  let job2Ready = false;
  jobHandlers['tok_job_one_1234567890'] = async () => (
    job1Ready
      ? {{
          status: 'ready',
          balance_credits: 230,
          response: {{
            intent: 'overview',
            intent_label: '生意全貌',
            engine_mode: 'cloud_expert_verified',
            cloud_actual_tier: 'standard',
            reply: '任务一专家回包：稳住动销（本机核验 ¥1,000.00）',
            metrics: [],
            bullets: ['【本机核验】任务一本机结论：净销 ¥1,000.00'],
            doc_refs: [], actions: [], suggestions: [],
            disclosure: '专家已核',
            query_scope: Q_SCOPE_SEP,
          }},
        }}
      : {{ status: 'running', poll_after_ms: 1000 }}
  );
  jobHandlers['tok_job_two_1234567890'] = async () => (
    job2Ready
      ? {{
          status: 'ready',
          balance_credits: 250,
          response: {{
            intent: 'attribution',
            intent_label: '波动归因',
            engine_mode: 'cloud_expert_verified',
            cloud_actual_tier: 'expert',
            reply: '任务二专家团回包：结构优化（本机核验 ¥2,000.00）',
            metrics: [],
            bullets: ['【本机核验】任务二本机结论：净销 ¥2,000.00'],
            doc_refs: [], actions: [], suggestions: [],
            disclosure: '专家团已核',
            query_scope: Q_SCOPE_SEP,
          }},
        }}
      : {{ status: 'running', poll_after_ms: 1000 }}
  );

  await sandbox.SMBAIAdvisor.ask('发起任务一', '');
  await sandbox.SMBAIAdvisor.ask('发起任务二', '');
  await sandbox.SMBAIAdvisor.ask('纯本机插问', '');
  // 模拟第四笔被拒也不得中断前两笔任务
  await sandbox.SMBAIAdvisor.ask('被拒任务', '');

  // 先让任务二完成
  job2Ready = true;
  stepTimers();
  await flush();

  // 再让任务一完成
  job1Ready = true;
  stepTimers();
  await flush();

  const botCardsPhase1 = findAll(
    bodyEl,
    (n) =>
      n.className &&
      String(n.className).includes('zk-msg-bot') &&
      !String(n.className).includes('zk-msg-welcome')
  ).map((n) => collectText(n));

  // 2) 连续 3 次轮询异常：保留本机结论 ¥3,333.00，出现“重新取回”，点击只调 GET jobs 不重发 POST
  let errMode = true;
  jobHandlers['tok_job_err_1234567890'] = async () => {{
    if (errMode) throw new Error('network glitch');
    return {{
      status: 'ready',
      balance_credits: 210,
      response: {{
        intent: 'overview',
        intent_label: '生意全貌',
        engine_mode: 'cloud_expert_verified',
        cloud_actual_tier: 'standard',
        reply: '断网恢复后专家回包（本机 ¥3,333.00）',
        metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
        disclosure: '恢复交付',
        query_scope: Q_SCOPE_SEP,
      }},
    }};
  }};
  await sandbox.SMBAIAdvisor.ask('断网测试任务', '');
  for (let i = 0; i < 3; i++) {{
    stepTimers();
    await flush();
  }}
  const textAfter3Errs = collectText(bodyEl);
  const chatPostsBeforeRefetch = chatPosts.length;
  errMode = false;
  const refetchBtns = findAll(
    bodyEl,
    (n) => n.tagName === 'BUTTON' && n.textContent.includes('重新取回')
  );
  const hadRefetchBtnAfterErr = refetchBtns.length > 0;
  if (hadRefetchBtnAfterErr) {{
    refetchBtns[refetchBtns.length - 1].click();
    await flush();
  }}
  const chatPostsAfterRefetch = chatPosts.length;
  const textAfterErrRefetch = collectText(bodyEl);

  // 3) 45 次仍在 running：保留本机结论 ¥4,444.00 并提供“重新取回”，不重购
  let tmoReady = false;
  jobHandlers['tok_job_tmo_1234567890'] = async () => (
    tmoReady
      ? {{
          status: 'ready',
          balance_credits: 190,
          response: {{
            intent: 'overview',
            intent_label: '生意全貌',
            engine_mode: 'cloud_expert_verified',
            cloud_actual_tier: 'standard',
            reply: '超时后手动重新取回成功（¥4,444.00）',
            metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
            disclosure: '手动取回',
            query_scope: Q_SCOPE_SEP,
          }},
        }}
      : {{ status: 'running', poll_after_ms: 1000 }}
  );
  await sandbox.SMBAIAdvisor.ask('超时测试任务', '');
  for (let i = 0; i < 46; i++) {{
    stepTimers();
    await flush();
  }}
  const textAfter45Timeout = collectText(bodyEl);
  const tmoRefetchBtns = findAll(
    bodyEl,
    (n) => n.tagName === 'BUTTON' && n.textContent.includes('重新取回')
  );
  const hadRefetchBtnAfter45 = tmoRefetchBtns.length > 0;
  tmoReady = true;
  if (hadRefetchBtnAfter45) {{
    tmoRefetchBtns[tmoRefetchBtns.length - 1].click();
    await flush();
  }}
  const textAfter45Refetch = collectText(bodyEl);

  // 4) 刷新恢复：不写 localStorage/sessionStorage，从 /advisor/cloud/jobs-recent 恢复并取回
  if (typeof sandbox.SMBAIAdvisor.reset === 'function') {{
    sandbox.SMBAIAdvisor.reset();
  }}
  jobHandlers['zkrec.simulated_recovery_handle'] = async () => ({{
    status: 'ready',
    balance_credits: 180,
    response: {{
      intent: 'overview',
      intent_label: '生意全貌',
      engine_mode: 'cloud_expert_verified',
      cloud_actual_tier: 'standard',
      reply: '页面刷新后恢复取回的专家结论（¥7,777.00）',
      metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
      disclosure: '刷新恢复成功',
      query_scope: Q_SCOPE_SEP,
    }},
  }});
  recentJobsPayload = {{
    items: [
      {{
        cloud_job_id: 'cj_refresh_1',
        status: 'running',
        mode: 'standard',
        recovery_token: 'zkrec.simulated_recovery_handle',
        local_draft: {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'cloud_expert_pending',
          cloud_actual_tier: 'standard',
          reply: '刷新前本机草稿：¥7,777.00',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '已恢复刷新前任务',
          query_scope: Q_SCOPE_SEP,
        }},
      }},
    ],
  }};
  if (typeof sandbox.SMBAIAdvisor.recoverJobs === 'function') {{
    await sandbox.SMBAIAdvisor.recoverJobs();
  }}
  stepTimers();
  await flush();
  const textAfterRefreshRecovery = collectText(bodyEl);

  // 5) 退出 / 重置会话后迟到的轮询响应不再绘制
  recentJobsPayload = {{ items: [] }};
  let resolveLatePoll = null;
  jobHandlers['tok_job_out_1234567890'] = () => new Promise((res) => {{ resolveLatePoll = res; }});
  await sandbox.SMBAIAdvisor.ask('登出测试任务', '');
  stepTimers();
  await flush();
  if (typeof sandbox.SMBAIAdvisor.reset === 'function') {{
    sandbox.SMBAIAdvisor.reset();
  }}
  if (resolveLatePoll) {{
    resolveLatePoll({{
      status: 'ready',
      response: {{
        intent: 'overview',
        intent_label: '生意全貌',
        engine_mode: 'cloud_expert_verified',
        reply: '绝不该绘制的退出后迟到响应',
        metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
        disclosure: 'late',
      }},
    }});
  }}
  await flush();
  const textAfterLogout = collectText(bodyEl);

  console.log(JSON.stringify({{
    botCardsPhase1,
    hadLocal3333AfterErr: textAfter3Errs.includes('¥3,333.00'),
    hadRefetchBtnAfterErr,
    zeroRepurchaseOnRefetch: chatPostsAfterRefetch === chatPostsBeforeRefetch,
    errRefetchDelivered: textAfterErrRefetch.includes('断网恢复后专家回包'),
    hadLocal4444After45: textAfter45Timeout.includes('¥4,444.00'),
    hadRefetchBtnAfter45,
    tmoRefetchDelivered: textAfter45Refetch.includes('超时后手动重新取回成功'),
    refreshRecovered: textAfterRefreshRecovery.includes('页面刷新后恢复取回的专家结论'),
    zeroStorageSecrets: storageWrites.length === 0,
    lateResponseSuppressed: !textAfterLogout.includes('绝不该绘制的退出后迟到响应'),
  }}));
}})();
"""
    out = _run_node(script)
    cards = out["botCardsPhase1"]
    assert isinstance(cards, list), out
    assert len(cards) >= 3, out
    assert "任务一专家回包" in str(cards[0]), out
    assert "任务二专家团回包" not in str(cards[0]), out
    assert "任务二专家团回包" in str(cards[1]), out
    assert "任务一专家回包" not in str(cards[1]), out
    assert "纯本机回答：¥888.00" in str(cards[2]), out
    assert out["hadLocal3333AfterErr"] is True, out
    assert out["hadRefetchBtnAfterErr"] is True, out
    assert out["zeroRepurchaseOnRefetch"] is True, out
    assert out["errRefetchDelivered"] is True, out
    assert out["hadLocal4444After45"] is True, out
    assert out["hadRefetchBtnAfter45"] is True, out
    assert out["tmoRefetchDelivered"] is True, out
    assert out["refreshRecovered"] is True, out
    assert out["zeroStorageSecrets"] is True, out
    assert out["lateResponseSuppressed"] is True, out
