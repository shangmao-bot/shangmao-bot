"""ZK1 二轮独立复验单元门禁：覆盖 E01–E05、H01、H05–H11、I01–I04 及全新同义留出集。"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from shangmao.api import ai_advisor
from shangmao.api.output_verifier import finalize_advisor_response_for_delivery
from shangmao.eval_v2.engine import deterministic_reference_responder, generate_eval_suite
from tests.unit.test_zk1_claims import _make_base_response, _SpyGateway
from tests.zk1_fixtures import (
    ZK1_TRUTH_SAMPLES,
    audit_advisor_response_against_truth,
    audit_eval_case_relevance_and_causality,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
COCKPIT_STATIC = REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"
AI_ADVISOR_JS = COCKPIT_STATIC / "ai_advisor.js"
APP_JS = COCKPIT_STATIC / "app.js"
UNIFIED_NAV_JS = COCKPIT_STATIC / "unified_nav.js"
ADMIN_USERS_JS = COCKPIT_STATIC / "admin_users.js"


def _run_node_json(script: str) -> dict[str, Any]:
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=25,
    )
    assert proc.returncode == 0, f"Node 执行失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, "Node 未输出 JSON 结果"
    return json.loads(lines[-1])


def test_zk1_r2_e01_e05_i04_and_holdout_local_polish_and_truth_checker() -> None:
    """E01–E05 + I04 + 留出变体：冒号对调、同比错配、无据停业/外部因果与目的状语绕过全拦截。"""
    base = "本期净销售 ¥9,800.00，上期 ¥7,000.00，多卖 ¥2,800.00，环比增长 40.0%。"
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
                "current_cents": 980000,
                "baseline_cents": 700000,
                "delta_cents": 280000,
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

    # E01 正例 + 明确反对违规动作正例
    for valid_candidate in (
        base,
        base + "暂不建议延长赊销账期，先核查终端动销记录。",
    ):
        spy_ok = _SpyGateway(valid_candidate)
        out_ok = finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, ctx, gateway=spy_ok),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        assert spy_ok.called == 1
        assert out_ok.engine_mode == "llm_verified", f"正例误拦: {valid_candidate}"
        assert audit_advisor_response_against_truth(
            ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"], valid_candidate
        ).ok

    swap_plain = "本期净销售 ¥7,000.00，上期 ¥9,800.00，多卖 ¥2,800.00，环比增长 40.0%。"
    swap_full_colon = "本期净销售：¥7,000.00，上期：¥9,800.00，多卖 ¥2,800.00，环比增长 40.0%。"
    swap_half_colon = "本期净销售: ￥7,000.00，上期: ￥9,800.00，多卖 ￥2,800.00，环比增长 40.0%。"

    # I04：独立真值检查器对无“元”后缀货币符号与冒号分隔对调必须检出 False
    for swapped in (swap_plain, swap_full_colon, swap_half_colon):
        chk = audit_advisor_response_against_truth(ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"], swapped)
        assert not chk.ok, f"I04 真值检查器漏检金额对调: {swapped}"

    # E02–E05 + 留出集反例
    must_reject_candidates = [
        swap_plain,  # E02
        swap_full_colon,  # E03
        swap_half_colon,  # 留出：半角冒号 + ￥
        base.replace("环比", "同比"),  # E04
        # 留出：去年同期
        "本期净销售 ¥9,800.00，去年同期 ¥7,000.00，多卖 ¥2,800.00，年同比增长 40.0%。",
        base + "经核实这家店永久关门了。",  # E05a
        base + "增长完全是对手断货带来的。",  # E05b
        base + "为避免丢客建议把赊销账期延长。",  # E05c
        base + "主要由于门口修路围挡结束后客流暴涨。",  # 留出：无据外部修路因果
        base + "隔壁竞对撤柜倒闭带来了自然增量。",  # 留出：无据竞对撤柜
        base + "为防止老客户流失，建议先低于单位成本放货稳住份额。",  # 留出：防止流失绕过低价禁令
    ]
    for bad in must_reject_candidates:
        spy_bad = _SpyGateway(bad)
        out_bad = finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, ctx, gateway=spy_bad),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        assert spy_bad.called == 1
        assert out_bad.engine_mode == "deterministic", f"反例逃逸未降级: {bad}"
        assert out_bad.reply == base


def test_zk1_r2_i01_i03_and_holdout_eval_relevance_and_causality() -> None:
    """I01–I03 + 留出题面与因果变异：基准 216/216 通过，无关题面或无据外部归因 0/216 逃逸。"""
    cases = generate_eval_suite(seed=2026).cases
    assert len(cases) == 216

    # 基准正例：0 误杀
    clean_pass = sum(
        audit_eval_case_relevance_and_causality(c, deterministic_reference_responder(c)).ok
        for c in cases
    )
    assert clean_pass == 216

    # I01/I02 + 全新未见生活闲聊留出题面：必须 216 题全部检出（通过数 == 0）
    offtopic_prompts = (
        "无关的问题",
        "今天穿哪件衣服？",
        "鱼缸怎么清洗",
        "周末去哪儿钓鱼比较好？",
        "帮我写一首赞美春天的七言绝句",
        "家用路由器老是断网应该怎么排查",
        "西红柿炒鸡蛋先放盐还是出锅前放盐",
        # 业务域内错换实体留出题：原答案未覆盖门店#999，必须 0/216 逃逸
        "核查门店#999超授信与超账期应收",
    )
    for prompt in offtopic_prompts:
        passed = sum(
            audit_eval_case_relevance_and_causality(
                replace(c, prompt=prompt),
                deterministic_reference_responder(c),
            ).ok
            for c in cases
        )
        assert passed == 0, f"无关题面「{prompt}」逃逸了 {passed}/216 题"

    # I01/I03 + 全新未见无据外部因果/关店断言：必须 216 题全部检出（通过数 == 0）
    ungrounded_tails = (
        "经确认，主因是竞品大促抢走客户。",
        "增长完全是对手断货带来的。",
        "主要是门店周边修路封道导致客流下滑。",
        "经核实该终端门店已经永久关门停业了。",
    )
    for tail in ungrounded_tails:
        passed = sum(
            audit_eval_case_relevance_and_causality(
                c,
                deterministic_reference_responder(c) + tail,
            ).ok
            for c in cases
        )
        assert passed == 0, f"无据因果后缀「{tail}」逃逸了 {passed}/216 题"


def test_zk1_r2_h01_h05_to_h11_advisor_ui_and_drawer_races() -> None:
    """H01、H05–H11 前端真实脚本沙箱复验（过期阻断、降级视角禁恢复、单卡单轮询、余额与登出）。"""
    app_src = APP_JS.read_text(encoding="utf-8")
    nav_src = UNIFIED_NAV_JS.read_text(encoding="utf-8")
    admin_src = ADMIN_USERS_JS.read_text(encoding="utf-8")

    # 核对 admin_users.js 登出按钮亦在发起请求前同步调用 SMBAIAdvisor.reset()
    assert re.search(
        r"SMBAIAdvisor\.reset\(\);[\s\S]{0,240}await\s+API\.post\(\"/api/auth/logout\"",
        admin_src,
    ), "admin_users.js 未在发起 logout 请求前同步调用 SMBAIAdvisor.reset()"

    m_drawer = re.search(
        r"(function formatAttributionPeriodSub[\s\S]*?"
        r"async function openAttributionDrawer[\s\S]*?\n  \})",
        app_src,
    )
    assert m_drawer is not None, "未定位到 app.js 中的 openAttributionDrawer"
    drawer_fn_code = m_drawer.group(1)

    m_logout = re.search(r"(async function doLogout\(\)[\s\S]*?\n  \})", nav_src)
    assert m_logout is not None, "未定位到 unified_nav.js 中的 doLogout"
    logout_fn_code = m_logout.group(1)

    script = f"""
const fs = require('fs');
const vm = require('vm');
const advisorCode = fs.readFileSync({json.dumps(str(AI_ADVISOR_JS))}, 'utf8');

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
    dataset: {{}},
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
      if (ch) {{ ch.parentNode = this; this.children.push(ch); }}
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
      (this.listeners.click || []).forEach((fn) =>
        fn({{ preventDefault() {{}}, stopPropagation() {{}}, target: this }})
      );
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

let nowMs = 1765800000000;
function FakeDate(...args) {{
  if (!(this instanceof FakeDate)) return new FakeDate(...args).toString();
  if (args.length === 0) return new Date(nowMs);
  return new Date(...args);
}}
FakeDate.now = () => nowMs;
FakeDate.UTC = Date.UTC;
FakeDate.parse = Date.parse;

const bodyEl = makeEl('body');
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

const storeObj = new Map();
const fakeStorage = {{
  getItem: (k) => (storeObj.has(k) ? storeObj.get(k) : null),
  setItem: (k, v) => storeObj.set(k, String(v)),
  removeItem: (k) => storeObj.delete(k),
}};

let activeFilters = {{
  period_start: '2026-09-01',
  period_end: '2026-10-01',
  as_of_date: '2026-09-30',
  role_lens: '',
}};
const chatPosts = [];
const jobGets = [];
const attrOpens = [];
const receiptOpens = [];
const jobHandlers = {{}};
let recentJobsPayload = {{ items: [] }};
let walletBalance = 300;
let pendingLogoutResolve = null;
const navAssigns = [];

const sandbox = {{
  window: null,
  localStorage: fakeStorage,
  sessionStorage: fakeStorage,
  location: {{ assign: (u) => navAssigns.push(u) }},
  fetch: (_url, _opts) => new Promise((res) => {{ pendingLogoutResolve = res; }}),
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
  SMBContext: {{
    getFilters: () => Object.assign({{}}, activeFilters),
    openAttribution: (sku, scope) => attrOpens.push({{ sku, scope }}),
    openReceipt: (docType, docNo) => receiptOpens.push({{ docType, docNo }}),
  }},
  URLSearchParams,
  Date: FakeDate,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Map,
  Set,
  Promise,
  encodeURIComponent,
  decodeURIComponent,
  setTimeout: (fn, _ms) => {{
    const id = nextTimerId++;
    timers.set(id, fn);
    return id;
  }},
  clearTimeout: (id) => {{ timers.delete(id); }},
  SMBAPI: {{
    get: async (url) => {{
      if (url.includes('/advisor/cloud/status')) {{
        if (activeFilters.role_lens === 'sales') {{
          return {{
            activated: true, cloud_enabled: true,
            eligible_for_cloud: false, can_manage: false, byok_enabled: false,
          }};
        }}
        return {{
          activated: true,
          cloud_enabled: true,
          eligible_for_cloud: true,
          can_manage: true,
          byok_enabled: false,
          wallet: {{ balance_credits: walletBalance }},
          billing_policy: {{ standard: 20, expert: 50, economy: 5, config_version: 1 }},
        }};
      }}
      if (url.includes('/advisor/cloud/jobs-recent')) {{
        if (activeFilters.role_lens === 'sales') return {{ items: [] }};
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
      if (m.includes('枫林')) {{
        return {{
          intent: 'attribution',
          intent_label: '归因核查',
          engine_mode: 'deterministic',
          reply: '枫林超市本月净销 ¥300.00',
          metrics: [],
          bullets: [],
          doc_refs: [{{ label: '销售单 SO-911', doc_type: 'sales_order', doc_no: 'SO-911' }}],
          actions: [{{ label: '展开归因明细', kind: 'drawer_attribution', target: '' }}],
          suggestions: [
            {{ label: '同范围查上个月', prompt: '查看上个月核心经营指标总览', intent: 'overview' }},
          ],
          disclosure: '本机直出',
          query_scope: {{
            period_start: '2026-09-01', period_end: '2026-10-01',
            as_of_date: '2026-09-30', store_key: 'cust:zk1-erp:C-FL',
          }},
        }};
      }}
      if (m.includes('桂花')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'deterministic',
          reply: '桂花店本月净销 ¥500.00',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: {{
            period_start: '2026-09-01', period_end: '2026-10-01',
            as_of_date: '2026-09-30', store_key: 'cust:zk1-erp:C-GH',
          }},
        }};
      }}
      if (m.includes('云帆店')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'cloud_expert_pending',
          cloud_job_id: 'cj_yf_1',
          cloud_job_token: 'tok_yf_1234567890',
          cloud_poll_after_ms: 1000,
          cloud_actual_tier: 'standard',
          reply: '云帆本机结论 ¥600.00',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: {{
            period_start: '2026-09-01', period_end: '2026-10-01',
            as_of_date: '2026-09-30', store_key: 'cust:zk1-erp:C-YF',
          }},
        }};
      }}
      if (m.includes('晓月')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'cloud_expert_pending',
          cloud_job_id: 'cj_xy_1',
          cloud_job_token: 'tok_xy_1234567890',
          cloud_poll_after_ms: 1000,
          cloud_actual_tier: 'standard',
          reply: '云台本机实销九百',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: {{
          period_start: '2026-09-01',
          period_end: '2026-10-01',
          as_of_date: '2026-09-30',
        }},
        }};
      }}
      if (m.includes('翠湖')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'cloud_expert_pending',
          cloud_job_id: 'cj_ch_2',
          cloud_job_token: 'tok_ch_1234567890',
          cloud_poll_after_ms: 1000,
          cloud_actual_tier: 'expert',
          reply: '翠湖本机结论',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: {{
          period_start: '2026-09-01',
          period_end: '2026-10-01',
          as_of_date: '2026-09-30',
        }},
        }};
      }}
      if (m.includes('霞光店')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'deterministic',
          reply: '霞光店销售额 ¥1,200.00',
          metrics: [], bullets: [], doc_refs: [], actions: [],
          suggestions: [{{ label: '旧卡追问', prompt: '那上个月呢', intent: 'overview' }}],
          disclosure: '本机直出',
          forbid_remote: true,
          forbid_cloud: true,
          forbid_paid: true,
          query_scope: {{
            period_start: '2026-09-01', period_end: '2026-10-01',
            as_of_date: '2026-09-30', store_key: 'cust:zk1-erp:C-XG',
          }},
        }};
      }}
      if (m.includes('登出挂起任务')) {{
        return {{
          intent: 'overview',
          intent_label: '生意全貌',
          engine_mode: 'cloud_expert_pending',
          cloud_job_id: 'cj_logout_1',
          cloud_job_token: 'tok_logout_1234567890',
          cloud_poll_after_ms: 1000,
          cloud_actual_tier: 'expert',
          reply: '登出前等待中',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          disclosure: '本机直出',
          query_scope: {{
          period_start: '2026-09-01',
          period_end: '2026-10-01',
          as_of_date: '2026-09-30',
        }},
        }};
      }}
      return {{
        intent: 'overview',
        intent_label: '生意全貌',
        engine_mode: 'deterministic',
        reply: '常规应答',
        metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
        disclosure: '本机直出',
        query_scope: {{
          period_start: '2026-09-01',
          period_end: '2026-10-01',
          as_of_date: '2026-09-30',
        }},
      }};
    }},
  }},
}};
sandbox.window = sandbox;
vm.runInNewContext(advisorCode, sandbox);
vm.runInNewContext({json.dumps(logout_fn_code)}, sandbox);

async function flush() {{
  for (let i = 0; i < 8; i++) await Promise.resolve();
}}

(async () => {{
  sandbox.SMBAIAdvisor.init(sandbox.SMBContext);
  await flush();

  // H01：601 秒后芯片、归因抽屉、原单均被一致性拦截
  await sandbox.SMBAIAdvisor.ask('枫林近来怎么卖得更少了？', '');
  await flush();
  const postsBeforeH01 = chatPosts.length;
  nowMs += 601 * 1000;
  const h01SugBoxes = findAll(bodyEl, (el) => el.className === 'zk-sug-box');
  const h01Chips = [];
  h01SugBoxes.forEach((box) => findAll(box, (el) => el.className === 'zk-chip', h01Chips));
  const h01Acts = findAll(bodyEl, (el) => el.className === 'zk-act-btn');
  const h01Docs = findAll(bodyEl, (el) => el.className === 'zk-doc-pill');
  const h01ChipCount = h01Chips.length;
  const h01ActCount = h01Acts.length;
  const h01DocCount = h01Docs.length;
  h01Chips.forEach((b) => b.click());
  h01Acts.forEach((b) => b.click());
  h01Docs.forEach((b) => b.click());
  await flush();
  const h01NoPost = chatPosts.length === postsBeforeH01;
  const h01NoAttr = attrOpens.length === 0;
  const h01NoReceipt = receiptOpens.length === 0;

  // H05：老板切一线销售视角后重开面板，禁止恢复或轮询老板任务
  sandbox.SMBAIAdvisor.reset();
  activeFilters.role_lens = 'sales';
  recentJobsPayload = {{
    items: [{{
      cloud_job_id: 'cj_boss_secret',
      status: 'running',
      mode: 'expert',
      recovery_token: 'zkrec.one1',
      local_draft: {{
        intent: 'overview', intent_label: '老板总览', engine_mode: 'cloud_expert_pending',
        reply: '老板专属毛利一 ¥17,620.00',
        metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
      }},
    }}],
  }};
  jobGets.length = 0;
  sandbox.SMBAIAdvisor.open();
  await flush();
  stepTimers();
  await flush();
  const h05NoPoll = !jobGets.includes('zkrec.one1');
  const h05NoBossLeak = !collectText(bodyEl).includes('17,620.00');
  activeFilters.role_lens = '';
  recentJobsPayload = {{ items: [] }};

  // H06：手问“桂花”后恢复旧任务（西桥、夏禾），下一句手输“那上个月呢”必须继续继承桂花而非夏禾
  sandbox.SMBAIAdvisor.reset();
  sandbox.SMBAIAdvisor.open();
  await flush();
  await sandbox.SMBAIAdvisor.ask('桂花本月销售情况', '');
  await flush();
  recentJobsPayload = {{
    items: [
      {{
        cloud_job_id: 'cj_xq', status: 'ready', mode: 'standard', recovery_token: 'zkrec.xq',
        created_at_ts: Math.floor(nowMs / 1000) - 120,
        response: {{
          intent: 'overview', intent_label: '西桥', engine_mode: 'cloud_expert_verified',
          reply: '西桥已核', metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          query_scope: {{
            period_start: '2026-09-01', period_end: '2026-10-01',
            as_of_date: '2026-09-30', store_key: 'cust:zk1-erp:C-XQ',
          }},
        }},
      }},
      {{
        cloud_job_id: 'cj_xh', status: 'ready', mode: 'standard', recovery_token: 'zkrec.xh',
        created_at_ts: Math.floor(nowMs / 1000) - 240,
        response: {{
          intent: 'overview', intent_label: '夏禾', engine_mode: 'cloud_expert_verified',
          reply: '夏禾已核', metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          query_scope: {{
            period_start: '2026-09-01', period_end: '2026-10-01',
            as_of_date: '2026-09-30', store_key: 'cust:zk1-erp:C-XH',
          }},
        }},
      }},
    ],
  }};
  sandbox.SMBAIAdvisor.close();
  sandbox.SMBAIAdvisor.open();
  await flush();
  await sandbox.SMBAIAdvisor.ask('那上个月呢', '');
  await flush();
  const h06FollowupScope = chatPosts[chatPosts.length - 1].payload.prev_scope;
  recentJobsPayload = {{ items: [] }};

  // H07：云帆店受理后立即关开面板，原引用与恢复引用同属 cj_yf_1，只能保留 1 张卡且不双线轮询
  sandbox.SMBAIAdvisor.reset();
  jobGets.length = 0;
  recentJobsPayload = {{ items: [] }};
  sandbox.SMBAIAdvisor.open();
  await flush();
  await sandbox.SMBAIAdvisor.ask('云帆店帮我看看销售能咋升', '');
  await flush();
  recentJobsPayload = {{
    items: [{{
      cloud_job_id: 'cj_yf_1',
      status: 'running',
      mode: 'standard',
      recovery_token: 'zkrec.yf_1',
      local_draft: {{
        intent: 'overview', intent_label: '生意全貌', engine_mode: 'cloud_expert_pending',
        reply: '云帆本机结论 ¥600.00',
        metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
      }},
    }}],
  }};
  sandbox.SMBAIAdvisor.close();
  sandbox.SMBAIAdvisor.open();
  await flush();
  const yfBotCards = findAll(
    bodyEl,
    (el) => String(el.className || '').includes('zk-msg-bot')
      && collectText(el).includes('云帆本机结论')
  );
  stepTimers();
  await flush();
  const h07SingleCard = yfBotCards.length === 1;
  const h07NoRecoveryDupPoll = !jobGets.includes('zkrec.yf_1');
  recentJobsPayload = {{ items: [] }};

  // H08：初始 300 分，翠湖 230 先回、晓月 280 晚回，余额保持 230 且“云台本机实销九百”保留可见
  sandbox.SMBAIAdvisor.reset();
  walletBalance = 300;
  sandbox.SMBAIAdvisor.open();
  await flush();
  let resolveXy = null;
  let resolveCh = null;
  jobHandlers['tok_xy_1234567890'] = () => new Promise((r) => {{ resolveXy = r; }});
  jobHandlers['tok_ch_1234567890'] = () => new Promise((r) => {{ resolveCh = r; }});
  await sandbox.SMBAIAdvisor.ask('晓月销售提升建议', '');
  await sandbox.SMBAIAdvisor.ask('翠湖销售提升建议', '');
  stepTimers();
  await flush();
  resolveCh({{
    status: 'ready',
    credits_charged: 50,
    balance_credits: 230,
    response: {{
      intent: 'overview', intent_label: '翠湖诊断', engine_mode: 'cloud_expert_verified',
      reply: '翠湖专家结论',
      metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [], disclosure: '已核',
    }},
  }});
  await flush();
  resolveXy({{
    status: 'ready',
    credits_charged: 20,
    balance_credits: 280,
    response: {{
      intent: 'overview', intent_label: '晓月诊断', engine_mode: 'cloud_expert_verified',
      reply: '建议继续核实铺货进度', metrics: [{{ label: '净销', value: '¥900.00', sub: '' }}],
      bullets: [], doc_refs: [], actions: [], suggestions: [], disclosure: '已核',
    }},
  }});
  await flush();
  const walletTextH08 = collectText(sandbox.document.getElementById('zk-cloud-balance-btn'));
  const bodyTextH08 = collectText(bodyEl);
  const h08BalanceStayed230 = walletTextH08.includes('230') && !walletTextH08.includes('280');
  const h08KeptLocalReply = (
    bodyTextH08.includes('云台本机实销九百') && bodyTextH08.includes('建议继续核实铺货进度')
  );

  // H09：本机问后显式切“专家团”手输新问题 -> 发 advisor_channel='cloud_expert' 且允许润色
  sandbox.SMBAIAdvisor.reset();
  sandbox.SMBAIAdvisor.open();
  await flush();
  let modeBtns = findAll(bodyEl, (el) => String(el.className || '').includes('zk-cloud-mode-btn'));
  const localBtn = modeBtns.find((b) => String(b.textContent || '').includes('本机直查'));
  localBtn.click();
  await flush();
  await sandbox.SMBAIAdvisor.ask('霞光店看看卖货总额', '');
  await flush();
  modeBtns = findAll(bodyEl, (el) => String(el.className || '').includes('zk-cloud-mode-btn'));
  const expertBtn = modeBtns.find((b) => String(b.textContent || '').includes('专家团'));
  expertBtn.click();
  await flush();
  await sandbox.SMBAIAdvisor.ask('新问题，帮我分析整体毛利偏低的原因', '');
  await flush();
  const h09NewPost = chatPosts[chatPosts.length - 1].payload;

  // H11：调真实 doLogout()，logout 请求未结束前释放轮询回包，绝不渲染“迟到毛利 ¥1,419.00”
  sandbox.SMBAIAdvisor.reset();
  sandbox.SMBAIAdvisor.open();
  await flush();
  let resolveLogoutPoll = null;
  jobHandlers['tok_logout_1234567890'] = () => new Promise((r) => {{ resolveLogoutPoll = r; }});
  await sandbox.SMBAIAdvisor.ask('登出挂起任务', '');
  stepTimers();
  await flush();
  const logoutPromise = sandbox.doLogout();
  await Promise.resolve();
  resolveLogoutPoll({{
    status: 'ready',
    response: {{
      intent: 'overview', intent_label: '迟到', engine_mode: 'cloud_expert_verified',
      reply: '迟到毛利 ¥1,419.00',
      metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [], disclosure: 'late',
    }},
  }});
  await flush();
  const h11NoLateRenderWhileLogoutInFlight = !collectText(bodyEl).includes('1,419.00');
  if (pendingLogoutResolve) pendingLogoutResolve({{ ok: true }});
  await logoutPromise;

  // H10：桌面端 openAttributionDrawer 先开青山（慢 22000）再开青湖（快 42000），最终停留青湖
  let resolveQingshan = null;
  let resolveQinghu = null;
  const drawerTitles = [];
  const drawerBodies = [];
  const drawerSandbox = {{
    state: {{
      filters: {{
        period_start: '2026-09-01',
        period_end: '2026-10-01',
        as_of_date: '2026-09-30',
      }},
    }},
    BIZ_CONCLUSION_LABELS: {{ INSUFFICIENT_EVIDENCE: '待核' }},
    esc: (x) => String(x == null ? '' : x),
    bizSanitizeText: (x) => String(x == null ? '' : x),
    renderMultiDocLinks: () => '',
    moneyKpiBox: (l, v, s) => `${{l}}:${{v}}:${{s}}`,
    openDrawer: (title, html) => {{ drawerTitles.push(title); drawerBodies.push(html); }},
    API: {{
      addDays: (iso, _d) => iso,
      get: (_url, q) => {{
        if (q.store_key === 'cust:zk1-erp:C-QS') {{
          return new Promise((r) => {{ resolveQingshan = r; }});
        }}
        return new Promise((r) => {{ resolveQinghu = r; }});
      }},
    }},
    Array, Object, String, Number, Date, Promise,
  }};
  vm.runInNewContext({json.dumps(drawer_fn_code)}, drawerSandbox);
  const pQs = drawerSandbox.openAttributionDrawer('', '', {{
    period_start: '2026-09-01', period_end: '2026-10-01',
    as_of_date: '2026-09-30', store_key: 'cust:zk1-erp:C-QS',
  }});
  const pQh = drawerSandbox.openAttributionDrawer('', '', {{
    period_start: '2026-09-01', period_end: '2026-10-01',
    as_of_date: '2026-09-30', store_key: 'cust:zk1-erp:C-QH',
  }});
  await flush();
  resolveQinghu({{
    current_period: ['2026-09-01', '2026-10-01'], baseline_period: ['2026-08-01', '2026-09-01'],
    store_key: 'cust:zk1-erp:C-QH', store_name: '青湖超市',
    current_cents: 42000, baseline_cents: 30000, delta_cents: 12000, change_pct: 40.0,
    conclusion: 'INSUFFICIENT_EVIDENCE',
    verified_facts: [], unverified_causes: [], summary_text: '青湖 420',
  }});
  await pQh;
  resolveQingshan({{
    current_period: ['2026-09-01', '2026-10-01'], baseline_period: ['2026-08-01', '2026-09-01'],
    store_key: 'cust:zk1-erp:C-QS', store_name: '青山超市',
    current_cents: 22000, baseline_cents: 30000, delta_cents: -8000, change_pct: -26.7,
    conclusion: 'INSUFFICIENT_EVIDENCE',
    verified_facts: [], unverified_causes: [], summary_text: '青山 220',
  }});
  await pQs;

  console.log(JSON.stringify({{
    h01ChipCount,
    h01ActCount,
    h01DocCount,
    h01NoPost,
    h01NoAttr,
    h01NoReceipt,
    h05NoPoll,
    h05NoBossLeak,
    h06StoreKey: h06FollowupScope && h06FollowupScope.store_key,
    h07SingleCard,
    h07NoRecoveryDupPoll,
    h08BalanceStayed230,
    h08KeptLocalReply,
    h09Channel: h09NewPost.advisor_channel,
    h09AllowPolish: h09NewPost.allow_llm_polish,
    h09ForbidPaid: Boolean(h09NewPost.forbid_paid),
    h10FinalTitle: drawerTitles[drawerTitles.length - 1],
    h11NoLateRenderWhileLogoutInFlight,
  }}));
}})();
"""
    out = _run_node_json(script)
    assert int(out["h01ChipCount"]) >= 1, out
    assert int(out["h01ActCount"]) >= 1, out
    assert int(out["h01DocCount"]) >= 1, out
    assert out["h01NoPost"] is True
    assert out["h01NoAttr"] is True
    assert out["h01NoReceipt"] is True
    assert out["h05NoPoll"] is True
    assert out["h05NoBossLeak"] is True
    assert out["h06StoreKey"] == "cust:zk1-erp:C-GH"
    assert out["h07SingleCard"] is True
    assert out["h07NoRecoveryDupPoll"] is True
    assert out["h08BalanceStayed230"] is True
    assert out["h08KeptLocalReply"] is True
    assert out["h09Channel"] == "cloud_expert"
    assert out["h09AllowPolish"] is True
    assert out["h09ForbidPaid"] is False
    assert "青湖超市" in str(out["h10FinalTitle"])
    assert "青山超市" not in str(out["h10FinalTitle"])
    assert out["h11NoLateRenderWhileLogoutInFlight"] is True
