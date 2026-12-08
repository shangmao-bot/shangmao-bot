"""TP-WO-04 前端 Node VM 回归测试：target_profit.js 极简问号气泡、四角色渲染与零 XSS。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_STATIC_DIR = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "shangmao"
    / "api"
    / "static"
    / "cockpit"
)


def test_target_profit_js_renders_all_roles_popovers_and_escapes_xss() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("本机未安装 node，跳过前端 VM 回归")

    js_path = (_STATIC_DIR / "target_profit.js").as_posix()
    script = f"""
const fs = require('fs');
const vm = require('vm');

function makeEl(tag) {{
  const node = {{
    tagName: String(tag || 'div').toUpperCase(),
    className: '',
    textContent: '',
    children: [],
    attrs: {{}},
    dataset: {{}},
    style: {{}},
    listeners: {{}},
    parentNode: null,
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); node.className = Array.from(this._set).join(' '); }},
      toggle(c, f) {{ if (f) this._set.add(c); else this._set.delete(c); }},
    }},
    appendChild(child) {{
      if (child && child.isFragment) {{
        for (const c of child.children) this.appendChild(c);
        return child;
      }}
      child.parentNode = this;
      this.children.push(child);
      return child;
    }},
    removeChild(child) {{
      const i = this.children.indexOf(child);
      if (i >= 0) this.children.splice(i, 1);
      child.parentNode = null;
    }},
    replaceChildren(...items) {{
      this.children = [];
      for (const it of items) this.appendChild(it);
    }},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return this.attrs[k]; }},
    addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
    contains(t) {{
      if (t === this) return true;
      return this.children.some((c) => c && typeof c.contains === 'function' && c.contains(t));
    }},
    getBoundingClientRect() {{
      return {{ left: 20, top: 40, bottom: 60, width: 17, height: 17 }};
    }},
  }};
  return node;
}}

function walkText(node) {{
  let out = node.textContent || '';
  for (const c of (node.children || [])) out += ' ' + walkText(c);
  return out;
}}

function findAll(node, pred, acc = []) {{
  if (pred(node)) acc.push(node);
  for (const c of (node.children || [])) findAll(c, pred, acc);
  return acc;
}}

const body = makeEl('body');
const docListeners = {{}};
const document = {{
  body,
  createElement: makeEl,
  createDocumentFragment() {{
    return {{
      isFragment: true,
      children: [],
      appendChild(c) {{ this.children.push(c); }},
    }};
  }},
  addEventListener(ev, fn) {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
}};
const sandbox = {{
  window: null,
  document,
  innerWidth: 1280,
  innerHeight: 800,
  SMBAPI: {{ get: async () => ({{}}), post: async () => ({{}}) }},
}};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({js_path!r}, 'utf8'), sandbox);

const TP = sandbox.SMBTargetProfit;
if (!TP || typeof TP.render !== 'function') throw new Error('SMBTargetProfit 未挂载');

// 1) 财务视角 + XSS 品牌名 + 点击问号 ? 弹窗展开与 Esc 关闭
const container = makeEl('main');
const finEnv = {{
  availability: {{ status: 'ready' }},
  data: {{
    view_mode: 'finance',
    anchor_period: '2026-09',
    window_type: 'full_month',
    remaining_days: 0,
    short_window_behavior_only: false,
    kpi: {{
      net_sales_completion_pct: 86,
      net_sales_actual_cents: 8600000,
      net_sales_target_cents: 10000000,
      purchase_completion_pct: 80,
      purchase_actual_cents: 4000000,
      purchase_target_cents: 5000000,
      total_margin_gap_cents: 320000,
      confirmed_std_brand_count: 2,
      incomplete_brand_count: 1,
      rebate_hold_brand_count: 1,
      rebate_hold_pending_cents: 530000,
    }},
    category_cards: [{{ category: '饮品', total: 2, missed: 1, gap_cents: 320000, hold: 1 }}],
    brands: [
      {{
        brand_key: 'cat:饮品',
        brand_display: '<img src=x onerror=alert(1)>清泉',
        category_label: '饮品',
        owner_name: '饮品组',
        target_basis: 'net_sales',
        completion_pct: 86,
        pace_hint: 'normal',
        net_sales_cents: 8600000,
        front_gp1_cents: 1800000,
        front_gm_bps: 2093,
        std_front_gm_bps: 2700,
        margin_gap_cents: 320000,
        break_even_status: 'rebate_dependent',
        break_even_fulfillment_pct: 52,
        risk_code: 'rebate_hold',
        risk_label: '靠厂投兜底',
      }},
    ],
    team_goals: [],
    unallocated_by_brand: [],
    orphaned_brand_keys: [],
    preview_rep_options: ['林青（城东一线）'],
  }},
}};

TP.render(container, finEnv, {{ isDemo: true, role: 'boss' }});
const finTxt = walkText(container);
if (!finTxt.includes('需兑现 ≥52%')) throw new Error('未渲染保本兑现底线');
if (!finTxt.includes('<img src=x onerror=alert(1)>清泉')) {{
  throw new Error('纯文本节点应保留原字面且零 DOM 注入');
}}
const imgNodes = findAll(container, (n) => n.tagName === 'IMG');
if (imgNodes.length !== 0) throw new Error('发生 XSS DOM 注入');

// 点击 ? 按钮展开气泡，再按 Escape 关闭
const helpBtns = findAll(container, (n) => n.className === 'tp-help-btn');
if (helpBtns.length < 5) throw new Error('缺少 ? 问号气泡触发器');
helpBtns[0].listeners.click[0]({{ stopPropagation() {{}} }});
const pops = findAll(body, (n) => n.className === 'tp-help-pop');
if (pops.length !== 1) throw new Error('点击 ? 后未弹出说明气泡');
for (const fn of (docListeners.keydown || [])) fn({{ key: 'Escape' }});
if (findAll(body, (n) => n.className === 'tp-help-pop').length !== 0) {{
  throw new Error('Esc 未关闭气泡');
}}

// 2) ops 视角：confirmed_purchase 品牌显示「进货保密」且绝不出现毛利/厂投字样
const opsEnv = {{
  availability: {{ status: 'ready' }},
  data: {{
    view_mode: 'ops',
    anchor_period: '2026-09',
    window_type: 'full_month',
    remaining_days: 0,
    short_window_behavior_only: false,
    brands: [
      {{
        brand_key: 'cat:粮油',
        brand_display: '优品粮油',
        category_label: '粮油',
        owner_name: '采销组',
        target_basis: 'confirmed_purchase',
        net_sales_actual_cents: null,
        completion_pct: 80,
        pace_hint: 'normal',
        inventory_days: 40,
        non_finance_risk_code: 'high_inventory',
        non_finance_risk_label: '库存可卖 40 天',
      }},
    ],
    team_goals: [],
    unallocated_by_brand: [],
    orphaned_brand_keys: [],
  }},
}};
TP.render(container, opsEnv, {{ isDemo: false, role: 'ops' }});
const opsTxt = walkText(container);
if (!opsTxt.includes('进货保密') || opsTxt.includes('差标准毛利')) {{
  throw new Error('ops 视角隔离异常');
}}

// 3) sales 视角渲染个人目标与待补铺货店
const salesEnv = {{
  availability: {{ status: 'ready' }},
  data: {{
    view_mode: 'sales_self',
    rep_user_id: 'rep_a',
    anchor_period: '2026-09',
    window_type: 'full_month',
    remaining_days: 0,
    goals: [
      {{
        brand_key: '__ALL__',
        brand_display: '全品牌汇总',
        net_sales_target_cents: 400000,
        actual_net_sales_cents: 340000,
        completion_pct: 85,
        remaining_cents: 60000,
        required_daily_cents: null,
        pace_hint: 'normal',
        target_dist_stores: 2,
        actual_dist_stores: 2,
      }},
    ],
    gap_stores: [
      {{
        canonical_key: 'cust:4',
        customer_name: '在效次店S4',
        dim_node_name: '本人片区',
        period_sales_cents: 40000,
        missing_a_count: 1,
        missing_a_names: ['压榨花生油'],
      }},
    ],
  }},
}};
TP.render(container, salesEnv, {{ isDemo: false, role: 'sales' }});
const salesTxt = walkText(container);
if (!salesTxt.includes('在效次店S4') || !salesTxt.includes('压榨花生油')) {{
  throw new Error('sales 视角缺口店未渲染');
}}
console.log('NODE_VM_OK');
"""
    res = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, f"Node VM 测试失败:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "NODE_VM_OK" in res.stdout
