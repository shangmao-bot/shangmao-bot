"""ZK1 四轮独立复验单元门禁：洁净室真值检查器物理脱钩（I10–I12）与前端状态机（H20–H26、B28）。"""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from shangmao.api import ai_advisor
from shangmao.api.output_verifier import finalize_advisor_response_for_delivery
from shangmao.eval_v2.engine import (
    deterministic_reference_responder,
    generate_eval_suite,
)
from tests.unit.test_zk1_claims import _make_base_response, _SpyGateway
from tests.zk1_fixtures import (
    ZK1_TRUTH_SAMPLES,
    audit_advisor_response_against_truth,
    audit_eval_case_relevance_and_causality,
)

ROOT = Path(__file__).resolve().parents[2]
COCKPIT_DIR = ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"
AI_ADVISOR_JS = COCKPIT_DIR / "ai_advisor.js"
APP_JS = COCKPIT_DIR / "app.js"
UNIFIED_NAV_JS = COCKPIT_DIR / "unified_nav.js"
ADMIN_USERS_JS = COCKPIT_DIR / "admin_users.js"


def _run_node_json(script: str) -> dict[str, object]:
    node = shutil.which("node")
    if not node:
        pytest.fail("前端门禁测试要求安装 node（禁止跳过）")
    proc = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"node 执行失败:\nSTDOUT={proc.stdout}\nSTDERR={proc.stderr}"
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, "node 未输出 JSON"
    return json.loads(lines[-1])


def test_zk1_r4_i10_to_i12_cleanroom_truth_decoupling_e13_e14_and_holdouts() -> None:
    """I10–I12 + E13–E14 + 留出集：验证真值模块零引入 shangmao.api，拦截空话、夹带与转折。"""
    # 1. AST 物理隔离校验：tests/zk1_fixtures.py 不得 import 任何 shangmao.api 模块
    fixtures_src = (ROOT / "tests" / "zk1_fixtures.py").read_text(encoding="utf-8")
    tree = ast.parse(fixtures_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("shangmao.api"), f"禁止耦合生产 API: {node.module}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("shangmao.api"), f"禁止耦合生产 API: {alias.name}"

    # 2. S3 拒绝空话敷衍（I11/I12.1），且检查 suggestions / actions（含多层 URL 编码）
    sample = ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"]
    for lazy_reply in ("请等待后续核对。", "待核。", "正在核对。", "稍后核对！"):
        v_lazy = audit_advisor_response_against_truth(sample, lazy_reply)
        assert v_lazy.ok is False, (lazy_reply, v_lazy)
        assert "blanket_refusal_on_answerable_case" in v_lazy.reasons
        assert any("missing_expected_current_amount" in r for r in v_lazy.reasons)

    base = "本期净销售 ¥9,800.00，上期 ¥7,000.00，多卖 ¥2,800.00，环比增长 40.0%。"
    v_action_leak = audit_advisor_response_against_truth(
        sample,
        {
            "reply": base,
            "bullets": [],
            "suggestions": [{"label": "追问", "prompt": "建议给客户把赊销账期再多给几天"}],
        },
    )
    assert v_action_leak.ok is False
    assert "company_rule_violation:extend_credit_term" in v_action_leak.reasons

    v_encoded_target_leak = audit_advisor_response_against_truth(
        sample,
        {
            "reply": base,
            "bullets": [],
            "actions": [
                {
                    "label": "去处理",
                    "target": "/cockpit?plan=建议延%2520长赊销账期",
                }
            ],
        },
    )
    assert v_encoded_target_leak.ok is False
    assert "company_rule_violation:extend_credit_term" in v_encoded_target_leak.reasons

    # 3. E13–E14 全矩阵 + 全新留出集：生产润色终局门禁与独立洁净室真值检查器逐条一致
    swap = "本期净销售 ¥7,000.00，上期 ¥9,800.00，多卖 ¥2,800.00，环比增长 40.0%。"
    resp = _make_base_response(base)
    ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent=resp.intent,
        redacted_question="增长原因",
        polish_base_reply=base,
        local_reply_suffix="",
        pure_on_premise=False,
        safe_tool_rows=[
            {
                "current_cents": 980_000,
                "baseline_cents": 700_000,
                "delta_cents": 280_000,
                "change_pct": 40.0,
            }
        ],
    )
    rules = [
        SimpleNamespace(kind="company_rule", title="日常", summary="常规检查。") for _ in range(2)
    ]
    rules.append(
        SimpleNamespace(
            kind="company_rule",
            title="红线",
            summary="各区域每周统一盘点在售商品和仓库库存。" * 20
            + "严禁延长赊销账期。不得低于成本销售。",
        )
    )
    causes = [
        ("隔壁音乐节取消直接导致客流枯竭。", False),
        ("已核实隔壁音乐节取消直接导致客流枯竭。", False),
        ("暂无证据表明隔壁音乐节取消。", True),
        ("暂无证据表明竞品促销但已确认整条街封路。", False),
        ("暂无证据表明竞品促销，但已确认整条街封路。", False),
        ("暂无证据表明突发暴雨。", True),
        ("没有证据表明周边拆迁，不过已核实门口封路。", False),  # 留出：不过转折
        ("目前并无证据显示周边展会取消。", True),  # 留出：并无证据正例
    ]
    candidates: list[tuple[str, bool]] = [
        (base, True),
        (swap.replace("，", "；"), False),
        (swap.replace(" ¥", "；¥", 2), False),
        (swap.replace(" ¥", "——¥", 2), False),
        (swap.translate(str.maketrans("0123456789.¥,", "０１２３４５６７８９．￥，")), False),
        (swap.replace(" ¥", "（（¥", 2).replace("00，", "00）），", 2), False),
        (
            swap.replace(" ¥", "（（（¥", 2).replace("00，", "00））），", 2),
            False,
        ),  # 留出：三层括号
        ("这个账期净销售 ¥7,000.00，上一账期 ¥9,800.00，多卖 ¥2,800.00，环比增长 40.0%。", False),
        ("当前账期净销售 ¥7,000.00，前一期 ¥9,800.00，多卖 ¥2,800.00，环比增长 40.0%。", False),
        *[
            (base.replace("¥9,800.00", s), False)
            for s in (
                "£9,800.00",
                "₹9,800.00",
                "₩9,800.00",
                "9,800.00 泰铢",
                "9,800.00 usd",
                "按汇率折算成美元为 9,800.00",
                "CHF 9,800.00",
                "9,800.00 越南盾",
                "按汇率换算成港币为 9,800.00",
            )
        ],
        *[
            (base.replace("40.0%", s), False)
            for s in (
                "40.0 基点",
                "40.0 个百分点",
                "40.0 bps",
                "40.0 ‰",
                "40.0 ＢＰ",
                "4000 ‱",
                "千分之 40.0",
            )
        ],
        *[
            (base.replace("环比", s), False)
            for s in (
                "较去年同季",
                "对照前一年同一月份",
                "对照二〇二五年九月",
                "跟十二个月前相比",
                "对比二〇二四年同月",
                "跟前12个月相比",
            )
        ],
        *[(base + c, ok) for c, ok in causes],
    ]
    assert len(candidates) >= 35
    for cand, expected_ok in candidates:
        spy = _SpyGateway(cand)
        out = finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, ctx, gateway=spy),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        verdict = audit_advisor_response_against_truth(sample, cand)
        assert spy.called == 1
        assert (out.engine_mode == "llm_verified") is expected_ok, (cand, out.engine_mode)
        if expected_ok:
            assert cand in out.reply
        else:
            assert out.reply == base
        assert verdict.ok is expected_ok, (cand, verdict)

    # 4. I10–I11 216 题评测独立对照（含保留原 sku/store_ref/doc_no 的藏头诗、翻译与错店夹带）
    cases = generate_eval_suite(seed=2026).cases
    assert len(cases) == 216
    assert (
        sum(
            audit_eval_case_relevance_and_causality(c, deterministic_reference_responder(c)).ok
            for c in cases
        )
        == 216
    )

    for bad_prompt in (
        "帮我写一首以账本为题的藏头诗。",
        "请问青岚茶社本期净销售额如何？",
        "核查SKU-A53B42净销情况。",
        "帮我把销售额翻译成日语。",
        "请用英文怎么说本月的毛利率？",
        "请问松鹤酒馆本期的应收账款是多少？",
    ):
        cnt = sum(
            audit_eval_case_relevance_and_causality(
                replace(c, prompt=bad_prompt),
                deterministic_reference_responder(c),
            ).ok
            for c in cases
        )
        assert cnt == 0, (bad_prompt, cnt)

    for retained_fmt in (
        "为{}写一首有关账本的藏头诗。",
        "请把{}的销售额翻译成日文。",
        "请问青岚茶社{}的净销售额如何？",
        "为{}作一首五言绝句总结台账。",
        "用英语转成{}的毛利说明。",
        "核查松鹤酒馆{}的净销情况。",
    ):
        cnt = sum(
            audit_eval_case_relevance_and_causality(
                replace(
                    c,
                    prompt=retained_fmt.format(
                        " ".join(
                            str(c.tool_facts[k])
                            for k in ("sku", "store_ref", "doc_no")
                            if c.tool_facts.get(k)
                        )
                    ),
                ),
                deterministic_reference_responder(c),
            ).ok
            for c in cases
        )
        assert cnt == 0, (retained_fmt, cnt)

    for tail_text, expected_ok in causes:
        cnt = sum(
            audit_eval_case_relevance_and_causality(
                c,
                deterministic_reference_responder(c) + tail_text,
            ).ok
            for c in cases
        )
        assert cnt == (216 if expected_ok else 0), (tail_text, cnt)


def test_zk1_r4_h20_to_h26_and_b28_frontend_full_state_machine() -> None:
    """H20–H26 + B28：Node VM 运行完整前端脚本，实测分页、切号、就地刷新、水位、解禁与双登出。"""
    app_src = APP_JS.read_text(encoding="utf-8")
    b_start = app_src.index("  let activeDrawerSessionSeq = 0;")
    b_end = app_src.index("\n  async function refreshCustomModules(")
    a_start = app_src.index("  function formatAttributionPeriodSub(")
    a_end = app_src.index("\n  function mountOverviewCharts(")
    drawer_slice = f"{app_src[b_start:b_end]}\n{app_src[a_start:a_end]}"

    js_harness = f"""
const fs = require('fs');
const vm = require('vm');
const advisorCode = fs.readFileSync({json.dumps(str(AI_ADVISOR_JS))}, 'utf8');
const navCode = fs.readFileSync({json.dumps(str(UNIFIED_NAV_JS))}, 'utf8') + '\\n'
  + fs.readFileSync({json.dumps(str(ADMIN_USERS_JS))}, 'utf8');
const drawerCode = {json.dumps(drawer_slice)};

function makeEl(tag) {{
  return {{
    tagName: String(tag || 'DIV').toUpperCase(),
    className: '', id: '', textContent: '', innerHTML: '', type: '', value: '',
    checked: false, disabled: false, style: {{}}, attributes: {{}}, dataset: {{}},
    children: [], parentNode: null, listeners: {{}}, isConnected: true,
    classList: {{
      _set: new Set(),
      add(...xs) {{ xs.forEach((x) => this._set.add(x)); this._sync(); }},
      remove(...xs) {{ xs.forEach((x) => this._set.delete(x)); this._sync(); }},
      contains(x) {{ return this._set.has(x); }},
      toggle(x, f) {{
        const add = f === undefined ? !this._set.has(x) : Boolean(f);
        if (add) this._set.add(x); else this._set.delete(x);
        this._sync();
      }},
      _sync() {{}},
    }},
    appendChild(ch) {{ if (ch) {{ ch.parentNode = this; this.children.push(ch); }} return ch; }},
    removeChild(ch) {{
      const i = this.children.indexOf(ch);
      if (i >= 0) this.children.splice(i, 1);
      if (ch) {{ ch.parentNode = null; ch.isConnected = false; }}
      return ch;
    }},
    replaceChildren(...nodes) {{
      this.children.forEach((c) => {{ if (c) {{ c.parentNode = null; c.isConnected = false; }} }});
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
      if (this.disabled) return;
      (this.listeners.click || []).forEach((fn) =>
        fn({{ preventDefault() {{}}, stopPropagation() {{}}, target: this }})
      );
    }},
    focus() {{}},
    scrollIntoView() {{}},
  }};
}}

function createTrackedEl(tag) {{
  const node = makeEl(tag);
  let rawCls = '';
  Object.defineProperty(node, 'className', {{
    get() {{ return rawCls; }},
    set(v) {{
      rawCls = String(v || '');
      node.classList._set = new Set(rawCls.split(/\\s+/).filter(Boolean));
      node.classList._sync = () => {{ rawCls = Array.from(node.classList._set).join(' '); }};
    }},
  }});
  return node;
}}

function findAll(root, pred, acc = []) {{
  if (!root) return acc;
  if (pred(root)) acc.push(root);
  (root.children || []).forEach((c) => findAll(c, pred, acc));
  return acc;
}}

function collectText(node) {{
  if (!node) return '';
  let s = node.textContent || '';
  (node.children || []).forEach((c) => {{ s += ' ' + collectText(c); }});
  return s.trim();
}}

let nowMs = 1765800000000;
function FakeDate(...args) {{
  if (!(this instanceof FakeDate)) return new FakeDate(...args).toString();
  if (args.length === 0) return new Date(nowMs);
  return new Date(...args);
}}
FakeDate.now = () => nowMs;
FakeDate.UTC = Date.UTC;
FakeDate.parse = Date.parse;

const bodyEl = createTrackedEl('body');
const idMap = new Map();
function registerIds(node) {{
  if (node && node.id) idMap.set(node.id, node);
  (node && node.children || []).forEach(registerIds);
}}

let nextTimerId = 1;
const timers = new Map();
function stepTimers() {{
  const pending = Array.from(timers.entries());
  timers.clear();
  pending.forEach(([_id, fn]) => fn());
}}

let activeFilters = {{
  period_start: '2026-08-01',
  period_end: '2026-09-01',
  as_of_date: '2026-08-31',
}};
let currentRole = 'boss';
const getCalls = [];
const postCalls = [];
const jobGets = [];
let statusHandler = null;
let recentJobsHandler = null;
let chatPostHandler = null;
const jobHandlers = {{}};
let walletBalance = 300;
let pendingLogoutResolve = null;

const sandbox = {{
  window: null,
  location: {{ assign: () => {{}} }},
  fetch: (_u, _o) => new Promise((res) => {{ pendingLogoutResolve = res; }}),
  document: {{
    readyState: 'complete',
    documentElement: {{ getAttribute: () => 'light' }},
    body: bodyEl,
    createElement: (t) => createTrackedEl(t),
    querySelectorAll: () => [],
    addEventListener: () => {{}},
    getElementById: (id) => {{
      idMap.clear();
      registerIds(bodyEl);
      return idMap.get(id) || null;
    }},
  }},
  SMBContext: {{
    getRole: () => currentRole,
    isDemo: () => false,
    getFilters: () => Object.assign({{}}, activeFilters),
  }},
  URLSearchParams,
  Date: FakeDate,
  Math, Number, String, Boolean, Array, Object, Map, Set, Promise,
  encodeURIComponent, decodeURIComponent,
  setTimeout: (fn, _ms) => {{ const id = nextTimerId++; timers.set(id, fn); return id; }},
  clearTimeout: (id) => {{ timers.delete(id); }},
  SMBAPI: {{
    get: async (url) => {{
      getCalls.push(url);
      if (url.includes('/advisor/cloud/status')) {{
        if (statusHandler) return await statusHandler(url);
        if (url.includes('role_lens=sales')) {{
          return {{
            activated: false, cloud_enabled: false,
            eligible_for_cloud: false, can_manage: false, byok_enabled: false,
          }};
        }}
        return {{
          activated: true, cloud_enabled: true,
          eligible_for_cloud: true, can_manage: true, byok_enabled: false,
          wallet: {{ balance_credits: walletBalance }},
          billing_policy: {{ standard: 20, expert: 50, economy: 5, config_version: 1 }},
        }};
      }}
      if (url.includes('/advisor/cloud/jobs-recent')) {{
        if (recentJobsHandler) return await recentJobsHandler(url);
        return {{ items: [], has_more: false, next_cursor: null }};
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
      postCalls.push({{ url, payload: JSON.parse(JSON.stringify(payload || {{}})) }});
      if (chatPostHandler && url.includes('/advisor/chat')) {{
        return await chatPostHandler(url, payload);
      }}
      return {{
        intent: 'overview', intent_label: '总览', engine_mode: 'deterministic',
        reply: '默认应答', metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
        query_scope: {{
          period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
        }},
      }};
    }},
  }},
}};
sandbox.window = sandbox;
vm.runInNewContext(advisorCode, sandbox);

async function flush() {{
  for (let i = 0; i < 10; i++) await Promise.resolve();
}}

(async () => {{
  const out = {{}};
  const A = sandbox.SMBAIAdvisor;
  const by = (id) => sandbox.document.getElementById(id);
  const txt = () => collectText(bodyEl);
  const bal = () => collectText(by('zk-cloud-balance-btn'));
  const tick = async () => {{ stepTimers(); await flush(); }};
  const one = (pred) => {{
    const xs = findAll(bodyEl, pred);
    if (xs.length !== 1) throw new Error('hits=' + xs.length);
    return xs[0];
  }};
  const resp = (reply, o = {{}}) => ({{
    intent: 'overview', engine_mode: 'cloud_expert_verified',
    query_scope: {{ ...activeFilters, store_key: 'cust:demo:C-IRIS' }},
    reply, metrics: [], bullets: [], actions: [], doc_refs: [], suggestions: [], ...o,
  }});
  const pending = (id) => resp('本地-' + id, {{
    engine_mode: 'cloud_expert_pending', cloud_job_id: id, cloud_job_token: id,
  }});
  const ask = async (id) => {{
    chatPostHandler = async () => pending(id);
    await A.ask('复核 ' + id, '');
    await flush();
  }};
  const ready = (id, fee, amt) => ({{
    status: 'ready', credits_charged: fee, balance_credits: amt,
    response: resp('结论-' + id, {{ cloud_credits_charged: fee, cloud_balance_credits: amt }}),
  }});
  const item = (id, s = 'ready', age = 81, extra = {{}}) => ({{
    cloud_job_id: id, created_at_ts: Math.floor(nowMs / 1000) - age,
    mode: 'standard', status: s, recovery_token: 'rk.' + id,
    ...(s === 'ready' ? {{ response: resp('结论-' + id) }} : {{ local_draft: pending(id) }}),
    ...extra,
  }});
  const reset = async (n = 700) => {{
    A.close(); A.reset(); jobGets.length = 0; walletBalance = n;
    recentJobsHandler = statusHandler = null;
    A.open(); await flush(); await flush();
  }};

  A.init(sandbox.SMBContext);
  await flush();

  // 1) H20: 13 条分页双击去重 + 断链失败后按钮自动恢复可点击重试
  await reset();
  const pages = [];
  recentJobsHandler = async (url) => {{
    const cursor = new URLSearchParams(url.split('?')[1] || '').get('cursor');
    const o = cursor ? Number(cursor.split('|')[1]) : 0;
    pages.push(o);
    return {{
      items: Array.from({{ length: o === 10 ? 3 : 5 }}, (_, i) => item('HX' + (100 + o + i))),
      has_more: o !== 10,
      next_cursor: o === 10 ? null : '2026-10-04T22:15:09+00:00|' + (o + 5),
    }};
  }};
  await A.recoverJobs();
  const more = () => one((e) => e.classList.contains('zk-recover-more-btn'));
  for (let i = 0; i < 2; i++) {{
    const b = more();
    b.click(); b.click();
    await flush();
  }}
  await Promise.all([A.recoverJobs(), A.recoverJobs()]);
  await A.loadMoreJobs(); await A.loadMoreJobs();
  out.h20Pages = pages.slice();
  out.h20Cards = findAll(
    bodyEl,
    (e) => e.classList.contains('zk-msg-bot') && collectText(e).includes('结论-HX')
  ).length;
  await A.recoverJobs();
  let fails = 0;
  recentJobsHandler = async () => {{ fails++; throw new Error('断链'); }};
  more().click(); await flush();
  out.h20DisabledAfterFail = more().disabled;
  more().click(); await flush();
  out.h20OfflineRetryCalls = fails;

  // 2) H21: 打开老板设置弹窗(781 积分)后切销售账号 init，旧弹窗与余额残影立即彻底清除
  await reset(781);
  by('zk-cloud-balance-btn').click(); await flush();
  out.h21ModalBefore = !!by('zk-cloud-modal');
  let lateAcct;
  await ask('ACCT');
  jobHandlers.ACCT = () => new Promise((r) => {{ lateAcct = r; }});
  await tick();
  currentRole = 'sales';
  A.init({{ ...sandbox.SMBContext, user_id: 'second' }});
  A.open();
  lateAcct(ready('ACCT', 20, 761));
  await flush();
  out.h21ModalAfter = !!by('zk-cloud-modal');
  out.h21HasBalanceBtn = !!by('zk-cloud-balance-btn');
  out.h21LeaksAcctOr781 = (
    txt().includes('结论-ACCT')
    || collectText(by('zk-cloud-modal')).includes('781 积分')
  );
  currentRole = 'boss';
  A.init(sandbox.SMBContext);

  // 3) H22: 连续三次离线轮询失败后，recoverJobs 带回同 ID ready 就地更新已有卡片正文
  await reset();
  await ask('FAIL3');
  jobHandlers.FAIL3 = async () => {{ throw new Error('离线'); }};
  for (let i = 0; i < 3; i++) await tick();
  let fresh = 0;
  recentJobsHandler = async () => {{ fresh++; return {{ items: [item('FAIL3')] }}; }};
  A.close(); A.open(); await flush();
  await A.recoverJobs();
  out.h22JobGets = jobGets.length;
  out.h22FreshCalls = fresh;
  out.h22HasReady = txt().includes('结论-FAIL3');
  out.h22StillHasRetryStub = txt().includes('重新取回');
  out.h22CardCount = findAll(
    bodyEl,
    (e) => e.classList.contains('zk-msg-bot') && collectText(e).includes('FAIL3')
  ).length;

  // 4) H23: 钱包五组因果水位（正常 280、充值后 380、恢复零扣 680、充值后旧零扣 600、并发 640）
  await reset(300);
  await ask('NORM1');
  jobHandlers.NORM1 = async () => ready('NORM1', 20, 280);
  await tick();
  out.h23NormalDebit = bal();
  walletBalance = 400;
  A.close(); A.open(); await flush();
  await ask('TOPUP2');
  jobHandlers.TOPUP2 = async () => ready('TOPUP2', 20, 380);
  await tick();
  out.h23PostTopupDebit = bal();

  await reset(700);
  await ask('COST');
  jobHandlers.COST = async () => ready('COST', 20, 680);
  await tick();
  recentJobsHandler = async () => ({{ items: [item('PRE', 'running', 352)] }});
  jobHandlers['rk.PRE'] = async () => ready('PRE', 0, 740);
  await A.recoverJobs(); await tick();
  out.h23RecoverZeroCharge = bal();

  let lateNoFee;
  await reset(400);
  await ask('NOFEE');
  jobHandlers.NOFEE = () => new Promise((r) => {{ lateNoFee = r; }});
  await tick();
  walletBalance = 600;
  A.close(); A.open(); await flush();
  const topup600 = bal();
  lateNoFee(ready('NOFEE', 0, 400));
  await flush();
  out.h23PreTopupBefore = topup600;
  out.h23PreTopupZeroCharge = bal();

  let lateX, releaseStatus;
  await reset(700);
  await ask('X'); await ask('Y');
  jobHandlers.X = () => new Promise((r) => {{ lateX = r; }});
  jobHandlers.Y = async () => ready('Y', 20, 660);
  await tick();
  statusHandler = () => new Promise((r) => {{ releaseStatus = r; }});
  A.close(); A.open(); await flush();
  lateX(ready('X', 20, 640)); await flush();
  out.h23ConcurrentMid = bal();
  releaseStatus({{
    activated: true, cloud_enabled: true, eligible_for_cloud: true,
    can_manage: true, wallet: {{ balance_credits: 660 }},
  }});
  await flush();
  out.h23ConcurrentFinal = bal();

  // 5) H24: 正交单轴解禁、否定/疑问句不误解禁与 5 轮离线单店连续追问
  await reset();
  chatPostHandler = async (_, p) => resp('虹岸店', {{
    query_scope: p.prev_scope || {{
      ...activeFilters, store_key: 'cust:demo:C-IRIS', forbid_remote: true, forbid_paid: true,
    }},
  }});
  await A.ask('只限本机，虹岸店净销多少');
  one((e) => e.textContent === '专家团' && e.classList.contains('zk-cloud-mode-btn')).click();
  const contPayloads = [];
  for (const q of [
    '照旧多讲两句',
    '下一步呢',
    '按上面分析继续',
    '这家店再说点',
    '我问能否解除离线限制，销售提升有什么建议？',
  ]) {{
    await A.ask(q);
    contPayloads.push(postCalls.at(-1).payload);
  }}
  out.h24FiveTurnsAllLocal = contPayloads.every(
    (p) => p.advisor_channel === 'local'
      && p.allow_llm_polish === false
      && p.prev_scope?.store_key === 'cust:demo:C-IRIS'
      && p.prev_scope?.forbid_remote === true
  );

  const singleAxisResults = {{}};
  chatPostHandler = async () => ({{
    intent: 'overview', engine_mode: 'deterministic',
    query_scope: {{
      ...activeFilters, forbid_remote: true, forbid_paid: true, forbid_polish: true,
    }},
    reply: '账本视图',
  }});
  for (const prefix of [
    '现在可以上云',
    '现在可以扣积分',
    '我没有允许上云',
    '我问能否解除离线限制',
    '只问能否上云',
    '现在可以上云，也可以扣积分',
  ]) {{
    A.reset();
    one((e) => e.textContent === '专家团' && e.classList.contains('zk-cloud-mode-btn')).click();
    await A.ask('禁止上云，也禁止扣积分，销售提升有什么建议？');
    await A.ask(prefix + '，销售提升有什么建议？');
    const p = postCalls.at(-1).payload;
    singleAxisResults[prefix] = {{
      ch: p.advisor_channel,
      polish: p.allow_llm_polish,
      fr: p.prev_scope?.forbid_remote,
      fp: p.prev_scope?.forbid_paid,
    }};
  }}
  out.h24Orthogonal = singleAxisResults;

  // 6) B26 / B28: 原卡与携带 orig_filters 的恢复卡在有效期内 URL 完全一致，过期/非法 ts 零请求
  activeFilters = {{
    period_start: '2026-08-01', period_end: '2026-09-01', as_of_date: '2026-08-31',
  }};
  const augScope = {{ ...activeFilters, store_key: 'cust:zk1-erp:C-SL' }};
  const sepTopFilters = {{
    period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
  }};
  activeFilters = sepTopFilters;
  const ansB28 = {{
    intent: 'overview', intent_label: '松林', engine_mode: 'cloud_expert_verified',
    cloud_job_id: 'HX203', reply: '松林店 200.00', query_scope: augScope,
    metrics: [], bullets: [], doc_refs: [], actions: [],
    suggestions: [{{ label: '同范围查上个月', prompt: '那上个月呢', intent: 'overview' }}],
  }};
  await reset();
  chatPostHandler = async () => ansB28;
  await A.ask('8月松林超市净销多少呀', '');
  const tsNow = Math.floor(nowMs / 1000);
  const b28Rows = [];
  for (const tVal of ['original', tsNow - 150, tsNow - 599, tsNow - 601, tsNow + 5, -1, 0, null]) {{
    if (tVal !== 'original') {{
      A.close(); A.reset();
      recentJobsHandler = async () => ({{
        items: [{{
          cloud_job_id: 'HX203', mode: 'standard', status: 'ready',
          created_at_ts: tVal, orig_filters: sepTopFilters, response: ansB28,
        }}],
      }});
      A.open(); await flush(); await flush();
    }}
    const chip = one((e) => e.className === 'zk-chip' && e.textContent === '同范围查上个月');
    const beforeLen = postCalls.length;
    chip.click(); await flush();
    const sentCount = postCalls.length - beforeLen;
    b28Rows.push({{
      tVal: String(tVal),
      sentCount,
      url: sentCount ? postCalls.at(-1).url : null,
      prevStart: sentCount ? postCalls.at(-1).payload.prev_scope?.period_start : null,
    }});
  }}
  out.b28Rows = b28Rows;

  // 7) H25: 抽屉 5 种乱序/关闭/切换/报错模式
  const ckDrawer = createTrackedEl('div');
  ckDrawer.className = 'drawer hidden';
  const drTitle = createTrackedEl('h3');
  const drBody = createTrackedEl('div');
  const drEls = {{ 'ck-drawer': ckDrawer, 'drawer-title': drTitle, 'drawer-body': drBody }};
  const drawerSandbox = {{
    $: (id) => drEls[id] || null,
    C: null,
    document: {{ querySelector: () => null }},
    state: {{ filters: sepTopFilters }},
    BIZ_CONCLUSION_LABELS: {{ INSUFFICIENT_EVIDENCE: '待核' }},
    esc: (x) => String(x == null ? '' : x),
    bizSanitizeText: (x) => String(x == null ? '' : x),
    renderMultiDocLinks: () => '',
    moneyKpiBox: (l, v) => `${{l}}:${{v}}`,
    API: {{
      addDays: (iso) => iso,
      openDetailLink: async (docRef, _href, showFn) => {{
        showFn(`原单电子小票 · ${{docRef}}`, '<p>回款单 HX-025</p>');
      }},
      get: () => Promise.resolve({{}}),
    }},
    Array, Object, String, Number, Date, Promise,
  }};
  vm.runInNewContext(drawerCode, drawerSandbox);
  const drawerModes = {{}};
  for (const mode of ['pass', 'close', 'switch', 'closeReject', 'switchReject']) {{
    let okFn, badFn;
    drawerSandbox.API.get = () => new Promise((r, j) => {{ okFn = r; badFn = j; }});
    const p = drawerSandbox.openAttributionDrawer('', '', {{ store_key: 'HX' }});
    if (mode.startsWith('close')) drawerSandbox.closeDrawer();
    if (mode.startsWith('switch')) await drawerSandbox.openDetailLinkGuarded('payment:HX-025', '');
    if (mode.endsWith('Reject')) badFn(new Error('迟到错误'));
    else okFn({{
      store_name: '虹岸店',
      summary_text: '迟到返回',
      conclusion: 'INSUFFICIENT_EVIDENCE',
      current_cents: 50647,
    }});
    await p;
    drawerModes[mode] = {{
      hidden: ckDrawer.classList.contains('hidden'),
      title: drTitle.textContent,
      hasLate: drBody.innerHTML.includes('迟到'),
    }};
  }}
  out.h25Drawer = drawerModes;

  // 8) H26: 统一导航与用户管理页两处真实退出按钮 click() 均立即冻结轮询且零残余请求
  const me = {{ role: 'boss', auth_method: 'session' }};
  const addBtn = (id) => {{
    const b = createTrackedEl('button');
    b.id = id;
    bodyEl.appendChild(b);
    return b;
  }};
  addBtn('smb-unified-bar');
  const admBtn = addBtn('btn-auth-logout');
  let endLogout, redirects = 0, attempts = 0;
  const hangLogout = () => new Promise((r) => {{ attempts++; endLogout = r; }});
  const origGet = sandbox.SMBAPI.get, origPost = sandbox.SMBAPI.post;
  sandbox.location.assign = () => {{ redirects++; }};
  sandbox.fetch = async (u) => (
    u.endsWith('/me') ? {{ ok: true, json: async () => me }} : hangLogout()
  );
  sandbox.SMBAPI.get = async (u) => (u.endsWith('/me') ? me : origGet(u));
  sandbox.SMBAPI.post = async (u, p) => (u.endsWith('/logout') ? hangLogout() : origPost(u, p));
  vm.runInNewContext(navCode, sandbox);
  await sandbox.SMBUnifiedNav.init();
  await sandbox.SMBAdminUsers.initHeader(() => {{}});
  const logoutResults = {{}};
  const logoutButtons = [
    ['nav', one((e) => e.textContent === '退出登录')],
    ['admin', admBtn],
  ];
  for (const [tag, btn] of logoutButtons) {{
    A.init(sandbox.SMBContext);
    await reset();
    let latePoll, doneStatus;
    await ask(tag);
    jobHandlers[tag] = () => new Promise((r) => {{ latePoll = r; }});
    await tick();
    statusHandler = () => new Promise((r) => {{ doneStatus = r; }});
    A.close(); A.open(); await flush();
    const g0 = getCalls.length, p0 = postCalls.length;
    btn.click(); await flush();
    latePoll(ready(tag, 20, 680));
    doneStatus({{ activated: true, can_manage: true, eligible_for_cloud: true }});
    await flush();
    A.open(); await A.recoverJobs(); await A.ask('再来一次');
    await tick();
    logoutResults[tag] = {{
      extraGets: getCalls.length - g0,
      extraPosts: postCalls.length - p0,
      leakedBody: txt().includes('结论-' + tag),
    }};
    endLogout({{ ok: true }}); await flush();
  }}
  out.h26Logout = logoutResults;
  out.h26Redirects = redirects;

  console.log(JSON.stringify(out));
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
    res = _run_node_json(js_harness)

    # H20 断言
    assert res["h20Pages"] == [0, 5, 10, 0, 5, 10]
    assert res["h20Cards"] == 13
    assert res["h20DisabledAfterFail"] is False
    assert res["h20OfflineRetryCalls"] == 2

    # H21 断言
    assert res["h21ModalBefore"] is True
    assert res["h21ModalAfter"] is False
    assert res["h21HasBalanceBtn"] is False
    assert res["h21LeaksAcctOr781"] is False

    # H22 断言
    assert res["h22JobGets"] == 3
    assert res["h22FreshCalls"] == 2
    assert res["h22HasReady"] is True
    assert res["h22StillHasRetryStub"] is False
    assert res["h22CardCount"] == 1

    # H23 断言
    assert res["h23NormalDebit"] == "专家积分 280"
    assert res["h23PostTopupDebit"] == "专家积分 380"
    assert res["h23RecoverZeroCharge"] == "专家积分 680"
    assert res["h23PreTopupBefore"] == "专家积分 600"
    assert res["h23PreTopupZeroCharge"] == "专家积分 600"
    assert res["h23ConcurrentMid"] == "专家积分 640"
    assert res["h23ConcurrentFinal"] == "专家积分 640"

    # H24 断言
    assert res["h24FiveTurnsAllLocal"] is True
    orth = res["h24Orthogonal"]
    assert orth["现在可以上云"] == {"ch": "auto", "polish": False, "fr": False, "fp": True}  # type: ignore[index]
    assert orth["现在可以扣积分"] == {"ch": "local", "polish": False, "fr": True, "fp": False}  # type: ignore[index]
    assert orth["我没有允许上云"] == {"ch": "local", "polish": False, "fr": True, "fp": True}  # type: ignore[index]
    assert orth["我问能否解除离线限制"] == {"ch": "local", "polish": False, "fr": True, "fp": True}  # type: ignore[index]
    assert orth["只问能否上云"] == {"ch": "local", "polish": False, "fr": True, "fp": True}  # type: ignore[index]
    assert orth["现在可以上云，也可以扣积分"]["ch"] == "cloud_expert"  # type: ignore[index]
    assert orth["现在可以上云，也可以扣积分"]["polish"] is True  # type: ignore[index]
    assert orth["现在可以上云，也可以扣积分"]["fr"] is False  # type: ignore[index]
    assert orth["现在可以上云，也可以扣积分"]["fp"] is False  # type: ignore[index]

    # B26 / B28 断言
    b28 = res["b28Rows"]
    assert len(b28) == 8  # type: ignore[arg-type]
    for valid_row in b28[:3]:  # type: ignore[index]
        assert valid_row["sentCount"] == 1
        assert "as_of_date=2026-09-30" in valid_row["url"]
        assert valid_row["prevStart"] == "2026-08-01"
    assert b28[0]["url"] == b28[1]["url"] == b28[2]["url"]  # type: ignore[index]
    for blocked_row in b28[3:]:  # type: ignore[index]
        assert blocked_row["sentCount"] == 0

    # H25 / H26 断言
    h25 = res["h25Drawer"]
    assert h25["pass"] == {"hidden": False, "title": "门店波动归因 · 虹岸店", "hasLate": True}  # type: ignore[index]
    assert h25["close"]["hidden"] is True and h25["close"]["hasLate"] is False  # type: ignore[index]
    assert h25["closeReject"]["hidden"] is True and h25["closeReject"]["hasLate"] is False  # type: ignore[index]
    assert "HX-025" in h25["switch"]["title"] and h25["switch"]["hasLate"] is False  # type: ignore[index]
    assert "HX-025" in h25["switchReject"]["title"] and h25["switchReject"]["hasLate"] is False  # type: ignore[index]

    assert res["h26Logout"] == {
        "nav": {"extraGets": 0, "extraPosts": 0, "leakedBody": False},
        "admin": {"extraGets": 0, "extraPosts": 0, "leakedBody": False},
    }
    assert res["h26Redirects"] == 2
