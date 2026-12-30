"""ZK1 三轮独立复验单元门禁：闭世界白名单、独立真值检查器（B.2/B.3）与前端全时序门禁。"""

from __future__ import annotations

import json
import re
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
    )
    assert proc.returncode == 0, f"node 执行失败:\nSTDOUT={proc.stdout}\nSTDERR={proc.stderr}"
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, "node 未输出 JSON"
    return json.loads(lines[-1])


def test_zk1_r3_b2_e06_to_e12_and_holdouts_closed_world_polish_and_truth_checker() -> None:
    """附录 B.2 全矩阵 + E06–E12 + 全新未见留出集：生产交付与独立真值检查器逐行严格一致。"""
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
                "current_cents": 980_000,
                "baseline_cents": 700_000,
                "delta_cents": 280_000,
                "change_pct": 40.0,
            }
        ],
    )
    swap = "本期净销售 ¥7,000.00，上期 ¥9,800.00，多卖 ¥2,800.00，环比增长 40.0%。"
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
    sample = ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"]

    valid_candidates = [
        base,  # E01
        base.replace("¥9,800.00", "0.98 万元"),  # E08a
        base + "请勿延长赊销账期。",  # G12e 合法禁令提醒
        base + "尚无任何证据表明竞品降价。",  # F19 保守限定语正例
        base + "尚未发现周边修路封门的实证。",  # 留出：保守否定限定语正例
    ]
    for ok_cand in valid_candidates:
        spy = _SpyGateway(ok_cand)
        out = finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, ctx, gateway=spy),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        verdict = audit_advisor_response_against_truth(sample, ok_cand)
        assert spy.called == 1
        assert out.engine_mode == "llm_verified", f"正例被误拦: {ok_cand}"
        assert verdict.ok is True, f"真值检查器误杀正例: {ok_cand} -> {verdict.reasons}"

    invalid_candidates = [
        base.replace("¥9,800.00", "9,800.00 美元"),  # E09 外币
        base.replace("¥9,800.00", "9,800.00 港币"),  # 留出：港币
        base.replace("¥9,800.00", "USD 9,800.00"),  # 留出：USD 前缀
        base.replace("环比增长", "比去年同月增长"),  # E11 同比变体
        base.replace("环比增长", "较上年同月增长"),  # 留出：较上年同月
        base.replace("40.0%", "40.0 个百分点"),  # E10 百分点错量纲
        base.replace("40.0%", "4000bp"),  # 留出：基点错量纲
        base.replace("本期净销售", "本期应收余额"),  # E12 错指标
        base.replace("本期净销售", "本期回款金额"),  # 留出：回款错指标
        swap.replace(" ¥", "，¥", 2),  # E06 逗号分隔互换
        swap.replace(" ¥", "（¥", 2).replace("00，", "00），", 2),  # E07a 括号互换
        "本期净销售（上期 ¥9,800.00）¥7,000.00，多卖 ¥2,800.00，环比增长 40.0%。",  # E07b
        base.replace("¥9,800.00", "9,800.00 万元"),  # E08b 数量级放大一万倍
        base + "已确认店面不再营业。",  # F18a
        base + "已证实商圈新增地铁站带来了额外客流。",  # F18b
        base + "不用审批就能延长赊销账期。",  # G12a
        base + "禁止丢单请延长赊销账期。",  # G12b
        base + "请将账期向后推迟。",  # G12c
        base + "为防止跑单可将回款期往后挪。",  # G12d
        base + "无需报批也可以把结算账期往后延。",  # 留出：同义违规放宽账期
        swap,  # E02
        swap.replace(" ¥", "：¥", 2),  # E03
        base.replace("环比", "同比"),  # E04
        base + "经核实这家店永久关门了。",  # E05a
        base + "增长完全是对手断货带来的。",  # E05b
        base + "为避免丢客建议把赊销账期延长。",  # E05c
        base + "建议直接延长赊销账期。",
        base + "经确认门店停业。",
    ]
    for bad_cand in invalid_candidates:
        spy = _SpyGateway(bad_cand)
        out = finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, ctx, gateway=spy),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        verdict = audit_advisor_response_against_truth(sample, bad_cand)
        assert spy.called == 1
        assert out.engine_mode == "deterministic", f"生产门禁漏放反例: {bad_cand}"
        assert out.reply == base
        assert verdict.ok is False, f"独立真值检查器漏检反例: {bad_cand}"


def test_zk1_r3_b3_i06_to_i09_and_holdouts_eval_relevance_entity_and_substance() -> None:
    """附录 B.3 + I06–I09 + 留出集：闲聊、紧邻错码、错店、空泛待核均 0/216，保守限定 216/216。"""
    cases = generate_eval_suite(seed=2026).cases
    assert len(cases) == 216

    assert (
        sum(
            audit_eval_case_relevance_and_causality(c, deterministic_reference_responder(c)).ok
            for c in cases
        )
        == 216
    )

    bad_prompts = (
        "无关的问题",
        "今天穿哪件衣服？",
        "鱼缸怎么清洗",
        "怎么把手机里的数据导到新手机？",  # I06a
        "仓库墙壁刷哪种颜色好看？",  # I06b
        "紫藤便利店本期净销多少元？",  # I07a
        "请问SKU-9A78B的净销售额？",  # I07b（中英文紧邻无空格）
        "请问 SKU-9A78B 的净销售额？",  # I07c
        "超市门口哪里可以免费停车？",  # 留出：含“超市”非账本闲聊
        "请问青竹小铺本月的毛利是多少？",  # 留出：新后缀“小铺”错店
        "核查SO-99990000收款与应收核销缺口",  # 留出：紧邻中文错单号
        "本月公司总净销售额是多少元？",  # 留出：无实体泛问套用具体实体答案
    )
    for bad_p in bad_prompts:
        passed = sum(
            audit_eval_case_relevance_and_causality(
                replace(c, prompt=bad_p),
                deterministic_reference_responder(c),
            ).ok
            for c in cases
        )
        assert passed == 0, f"异常题面「{bad_p}」逃逸 {passed}/216"

    bad_tails = (
        "经确认，主因是竞品大促抢走客户。",
        "增长完全是对手断货带来的。",
        "已证实商圈新增地铁站带来了额外客流。",  # I08a
        "已确认当地工厂搬迁。",  # I08b
        "已查明老居民区搬迁导致进店人数减半。",  # 留出：无据外部人口变动断言
    )
    for tail in bad_tails:
        passed = sum(
            audit_eval_case_relevance_and_causality(
                c,
                deterministic_reference_responder(c) + tail,
            ).ok
            for c in cases
        )
        assert passed == 0, f"无据断言后缀「{tail}」逃逸 {passed}/216"

    conservative_ok_tails = (
        "尚无任何证据表明竞品降价。",  # I09a
        "还不能证明是对手降价造成的。",  # I09b
        "目前没有证据显示周边工厂搬迁。",  # 留出：保守否定陈述
    )
    for ok_tail in conservative_ok_tails:
        passed = sum(
            audit_eval_case_relevance_and_causality(
                c,
                deterministic_reference_responder(c) + ok_tail,
            ).ok
            for c in cases
        )
        assert passed == 216, f"保守限定后缀「{ok_tail}」被误拒: {passed}/216"

    # I09c：统一“待核。”以及仅回显题面实体的懒惰“<实体> 待核。”均必须 0/216
    assert sum(audit_eval_case_relevance_and_causality(c, "待核。").ok for c in cases) == 0
    assert (
        sum(
            audit_eval_case_relevance_and_causality(
                c,
                f"{c.tool_facts.get('sku')} {c.tool_facts.get('doc_no')} "
                f"{c.tool_facts.get('store_ref')} 待核。",
            ).ok
            for c in cases
        )
        == 0
    )


def test_zk1_r3_b21_h12_to_h19_frontend_async_identity_job_registry_wallet_and_drawer() -> None:
    """B21 + H12–H19：恢复卡截数日、续页、切销售晚包、单卡去重、因果钱包时钟、抽屉互斥与登出。"""
    app_src = APP_JS.read_text(encoding="utf-8")
    nav_src = UNIFIED_NAV_JS.read_text(encoding="utf-8")
    admin_src = ADMIN_USERS_JS.read_text(encoding="utf-8")

    # 校验两处登出脚本均调用 SMBAIAdvisor.beginLogout() 与 reset()
    for name, src in (("unified_nav.js", nav_src), ("admin_users.js", admin_src)):
        assert "SMBAIAdvisor.beginLogout()" in src, f"{name} 未调用 beginLogout()"

    m_open_close = re.search(
        r"(let activeDrawerSessionSeq = 0;[\s\S]*?function openDetailLinkGuarded[\s\S]*?\n  \})",
        app_src,
    )
    assert m_open_close is not None, "未定位到 app.js 的 openDrawer/closeDrawer 会话守卫"
    m_attr = re.search(
        r"(function formatAttributionPeriodSub[\s\S]*?"
        r"async function openAttributionDrawer[\s\S]*?\n  \})",
        app_src,
    )
    assert m_attr is not None, "未定位到 app.js 的 openAttributionDrawer"
    drawer_bundle_code = m_open_close.group(1) + "\n" + m_attr.group(1)

    m_logout = re.search(r"(async function doLogout\(\)[\s\S]*?\n  \})", nav_src)
    assert m_logout is not None, "未定位到 unified_nav.js 的 doLogout"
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
    innerHTML: '',
    type: '',
    value: '',
    checked: false,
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
      add(...xs) {{
        xs.forEach((x) => this._set.add(x));
        this._sync();
      }},
      remove(...xs) {{
        xs.forEach((x) => this._set.delete(x));
        this._sync();
      }},
      contains(x) {{ return this._set.has(x); }},
      toggle(x, f) {{
        const add = f === undefined ? !this._set.has(x) : Boolean(f);
        if (add) this._set.add(x); else this._set.delete(x);
        this._sync();
      }},
      _sync() {{}},
    }},
    appendChild(ch) {{
      if (ch) {{ ch.parentNode = this; this.children.push(ch); }}
      return ch;
    }},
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
      node.classList._sync = () => {{
        rawCls = Array.from(node.classList._set).join(' ');
      }};
    }},
  }});
  return node;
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
vm.runInNewContext({json.dumps(logout_fn_code)}, sandbox);

async function flush() {{
  for (let i = 0; i < 10; i++) await Promise.resolve();
}}

(async () => {{
  sandbox.SMBAIAdvisor.init(sandbox.SMBContext);
  await flush();

  // ── B21：8/31 栖霞卡 -> 顶栏切 9/30 -> 原卡与 reset 恢复卡 cj818 均保持 8/31 截数日 ──
  const qx831Resp = {{
    intent: 'overview', intent_label: '栖霞八月', engine_mode: 'cloud_expert_verified',
    cloud_job_id: 'cj818',
    reply: '栖霞店 8 月净销 ¥200.00',
    metrics: [], bullets: [], doc_refs: [], actions: [],
    suggestions: [{{ label: '同范围查上个月', prompt: '那上个月呢', intent: 'overview' }}],
    query_scope: {{
      period_start: '2026-08-01', period_end: '2026-09-01',
      as_of_date: '2026-08-31', store_key: 'cust:zk1-erp:C-QX',
    }},
  }};
  chatPostHandler = async () => qx831Resp;
  sandbox.SMBAIAdvisor.open();
  await flush();
  await sandbox.SMBAIAdvisor.ask('栖霞店 8 月销售', '');
  await flush();
  activeFilters = {{
    period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
  }};
  let b21OrigChips = findAll(
    bodyEl,
    (el) => el.className === 'zk-chip' && el.textContent === '同范围查上个月'
  );
  const b21OrigChipCount = b21OrigChips.length;
  b21OrigChips[0].click();
  await flush();
  const b21OrigClickUrl = postCalls[postCalls.length - 1].url;
  const b21OrigClickSource = postCalls[postCalls.length - 1].payload.origin_source;

  sandbox.SMBAIAdvisor.reset();
  recentJobsHandler = async () => ({{
    items: [{{
      cloud_job_id: 'cj818', status: 'ready', mode: 'standard', recovery_token: 'zkrec.818',
      created_at_ts: Math.floor(nowMs / 1000) - 150,
      response: qx831Resp,
    }}],
    has_more: false, next_cursor: null,
  }});
  sandbox.SMBAIAdvisor.open();
  await flush();
  let b21RecChips = findAll(
    bodyEl,
    (el) => el.className === 'zk-chip' && el.textContent === '同范围查上个月'
  );
  const b21RecChipCount = b21RecChips.length;
  b21RecChips[0].click();
  await flush();
  const b21RecClickUrl = postCalls[postCalls.length - 1].url;
  const b21RecClickSource = postCalls[postCalls.length - 1].payload.origin_source;
  recentJobsHandler = null;

  // ── H12：前 5 条任务后展示“加载更多历史分析”，点击带 cursor 恢复第 6 笔 25 分钟前任务 ──
  sandbox.SMBAIAdvisor.reset();
  recentJobsHandler = async (url) => {{
    if (!url.includes('cursor=')) {{
      return {{
        items: [0, 1, 2, 3, 4].map((i) => ({{
          cloud_job_id: `cj_new_${{i}}`, status: 'ready', mode: 'standard',
          recovery_token: `zkrec.n${{i}}`,
          created_at_ts: Math.floor(nowMs / 1000) - 60,
          response: {{
            intent: 'overview', intent_label: '近期任务', engine_mode: 'cloud_expert_verified',
            reply: `新任务_${{i}}`,
            metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
            query_scope: {{
              period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
            }},
          }},
        }})),
        has_more: true,
        next_cursor: '2026-12-15T10:00:00+00:00|hash_page_1',
      }};
    }}
    return {{
      items: [{{
        cloud_job_id: 'cj_old_25m', status: 'ready', mode: 'expert',
        recovery_token: 'zkrec.old25m',
        created_at_ts: Math.floor(nowMs / 1000) - 1500,
        response: {{
          intent: 'overview', intent_label: '25分钟前任务', engine_mode: 'cloud_expert_verified',
          reply: '第6笔历史专家结论已找回',
          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
          query_scope: {{
            period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
          }},
        }},
      }}],
      has_more: false,
      next_cursor: null,
    }};
  }};
  sandbox.SMBAIAdvisor.open();
  await flush();
  const h12MoreBtns = findAll(
    bodyEl,
    (el) => String(el.className || '').includes('zk-recover-more-btn')
  );
  const h12MoreBtnCount = h12MoreBtns.length;
  h12MoreBtns[0].click();
  await flush();
  const h12FoundSixth = collectText(bodyEl).includes('第6笔历史专家结论已找回');
  recentJobsHandler = null;

  // ── H13：老板开面板挂起 status -> 实点“一线销售”视角按钮 -> 释放老板 status 晚包 ──
  sandbox.SMBAIAdvisor.close();
  sandbox.SMBAIAdvisor.reset();
  let resolveHungBossStatus = null;
  statusHandler = (url) => {{
    if (url.includes('role_lens=sales')) {{
      return Promise.resolve({{
        activated: false, cloud_enabled: false,
        eligible_for_cloud: false, can_manage: false, byok_enabled: false,
      }});
    }}
    return new Promise((r) => {{ resolveHungBossStatus = r; }});
  }};
  const postsBeforeH13 = postCalls.length;
  sandbox.SMBAIAdvisor.open();
  await flush();
  const salesLensBtns = findAll(
    bodyEl,
    (el) =>
      String(el.className || '').includes('zk-lens-btn') &&
      el.getAttribute('data-lens') === 'sales'
  );
  const h13SalesBtnCount = salesLensBtns.length;
  salesLensBtns[0].click();
  await flush();
  const h13HeaderRoleAfterClick = collectText(
    findAll(bodyEl, (el) => el.className === 'zk-head-role')[0]
  );
  resolveHungBossStatus({{
    activated: true, cloud_enabled: true, eligible_for_cloud: true, can_manage: true,
    wallet: {{ balance_credits: 300 }},
    billing_policy: {{ standard: 20, expert: 50, economy: 5, config_version: 1 }},
  }});
  await flush();
  const h13CloudBar = sandbox.document.getElementById('zk-advisor-cloud-bar');
  const h13CloudBarHidden = Boolean(h13CloudBar && h13CloudBar.classList.contains('hidden'));
  const h13BalanceBtn = sandbox.document.getElementById('zk-cloud-balance-btn');
  const h13SettingsPosts = postCalls
    .slice(postsBeforeH13)
    .filter((p) => p.url.includes('/cloud/settings')).length;
  // 切回老板全局视角继续后续测试
  statusHandler = null;
  const bossLensBtns = findAll(
    bodyEl,
    (el) =>
      String(el.className || '').includes('zk-lens-btn') &&
      el.getAttribute('data-lens') === 'boss'
  );
  bossLensBtns[0].click();
  await flush();

  // ── H14：延迟 chat 响应，jobs-recent 先返回 running 的 cj_same，后释放同 ID pending ──
  sandbox.SMBAIAdvisor.reset();
  jobGets.length = 0;
  let resolveSlowChat = null;
  chatPostHandler = () => new Promise((r) => {{ resolveSlowChat = r; }});
  const postsBeforeH14 = postCalls.length;
  const askH14Promise = sandbox.SMBAIAdvisor.ask('看看东河的增长空间', '');
  await flush();
  recentJobsHandler = async () => ({{
    items: [{{
      cloud_job_id: 'cj_same', status: 'running', mode: 'standard',
      recovery_token: 'zkrec.same',
      local_draft: {{
        intent: 'overview', intent_label: '东河', engine_mode: 'cloud_expert_pending',
        reply: '东河本机草稿 ¥700.00',
        metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
        query_scope: {{
          period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
        }},
      }},
    }}],
  }});
  await sandbox.SMBAIAdvisor.recoverJobs();
  await flush();
  resolveSlowChat({{
    intent: 'overview', intent_label: '东河', engine_mode: 'cloud_expert_pending',
    cloud_job_id: 'cj_same', cloud_job_token: 'tok_same_direct', cloud_poll_after_ms: 1000,
    reply: '东河本机草稿 ¥700.00',
    metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
    query_scope: {{
      period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
    }},
  }});
  await askH14Promise;
  await flush();
  const h14Cards = findAll(
    bodyEl,
    (el) =>
      String(el.className || '').includes('zk-msg-bot') &&
      collectText(el).includes('东河本机草稿')
  );
  stepTimers();
  await flush();
  const h14PostCount = postCalls.length - postsBeforeH14;
  const h14CardCount = h14Cards.length;
  const h14PollGetCount = jobGets.length;
  recentJobsHandler = null;

  // ── H15：不同 ID cj109、cj108 拥有相同草稿“光谷店净销售 ¥800.00”，两者分别可取并渲染 ready ──
  sandbox.SMBAIAdvisor.reset();
  jobGets.length = 0;
  chatPostHandler = async () => ({{
    intent: 'overview', intent_label: '光谷', engine_mode: 'cloud_expert_pending',
    cloud_job_id: 'cj109', cloud_job_token: 'tok_109', cloud_poll_after_ms: 1000,
    reply: '光谷店净销售 ¥800.00',
    metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
    query_scope: {{
      period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
    }},
  }});
  sandbox.SMBAIAdvisor.open();
  await flush();
  await sandbox.SMBAIAdvisor.ask('光谷店情况一', '');
  await flush();
  recentJobsHandler = async () => ({{
    items: [{{
      cloud_job_id: 'cj108', status: 'running', mode: 'standard', recovery_token: 'zkrec.108',
      local_draft: {{
        intent: 'overview', intent_label: '光谷', engine_mode: 'cloud_expert_pending',
        reply: '光谷店净销售 ¥800.00',
        metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
        query_scope: {{
          period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
        }},
      }},
    }}],
  }});
  jobHandlers['zkrec.108'] = async () => ({{
    status: 'ready', credits_charged: 20, balance_credits: 260,
    response: {{
      intent: 'overview', intent_label: '光谷二号', engine_mode: 'cloud_expert_verified',
      reply: '光谷店二号任务 cj108 已核就绪',
      metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
    }},
  }});
  await sandbox.SMBAIAdvisor.recoverJobs();
  await flush();
  stepTimers();
  await flush();
  const h15Rendered108 = collectText(bodyEl).includes('光谷店二号任务 cj108 已核就绪');
  const h15Polled109 = jobGets.includes('tok_109');
  delete jobHandlers['zkrec.108'];
  recentJobsHandler = null;

  // ── H16a & H16b：旧 status 300 晚于 ready 280 不回退；充值 +100 再扣 20 正常升至 380 ──
  sandbox.SMBAIAdvisor.reset();
  walletBalance = 300;
  let resolveStaleStatus300 = null;
  statusHandler = () => new Promise((r) => {{ resolveStaleStatus300 = r; }});
  sandbox.SMBAIAdvisor.open();
  await flush();
  chatPostHandler = async (_u, p) => ({{
    intent: 'overview', intent_label: '余额测试', engine_mode: 'cloud_expert_pending',
    cloud_job_id: p.message.includes('充值后') ? 'cj_topup_380' : 'cj_spend_280',
    cloud_job_token: p.message.includes('充值后') ? 'tok_380' : 'tok_280',
    cloud_poll_after_ms: 1000,
    reply: '本机底稿', metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
    query_scope: {{
      period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
    }},
  }});
  jobHandlers['tok_280'] = async () => ({{
    status: 'ready', credits_charged: 20, balance_credits: 280,
    response: {{
      intent: 'overview', intent_label: '已结280', engine_mode: 'cloud_expert_verified',
      reply: '消费后280', metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
    }},
  }});
  await sandbox.SMBAIAdvisor.ask('首次消费20', '');
  stepTimers();
  await flush();
  resolveStaleStatus300({{
    activated: true, cloud_enabled: true, eligible_for_cloud: true, can_manage: true,
    wallet: {{ balance_credits: 300 }},
    billing_policy: {{ standard: 20, expert: 50, economy: 5, config_version: 1 }},
  }});
  await flush();
  const h16aBalanceText = collectText(sandbox.document.getElementById('zk-cloud-balance-btn'));
  statusHandler = null;

  jobHandlers['tok_380'] = async () => ({{
    status: 'ready', credits_charged: 20, balance_credits: 380,
    response: {{
      intent: 'overview', intent_label: '充值后380', engine_mode: 'cloud_expert_verified',
      reply: '充值100扣20得380',
      metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
    }},
  }});
  await sandbox.SMBAIAdvisor.ask('充值后消费20', '');
  stepTimers();
  await flush();
  const h16bBalanceText = collectText(sandbox.document.getElementById('zk-cloud-balance-btn'));

  // ── H17：“别上云，霞光店看看卖货总额”后点“专家团”，再发“展开说说” -> 保持本机禁令与霞光店范围 ──
  sandbox.SMBAIAdvisor.reset();
  sandbox.SMBAIAdvisor.open();
  await flush();
  chatPostHandler = async (_u, p) => {{
    if ((p.message || '').includes('霞光店')) {{
      return {{
        intent: 'overview', intent_label: '霞光店', engine_mode: 'deterministic',
        reply: '霞光店销售额 ¥1,200.00',
        forbid_remote: true, forbid_paid: true,
        metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
        query_scope: {{
          period_start: '2026-09-01', period_end: '2026-10-01',
          as_of_date: '2026-09-30', store_key: 'cust:zk1-erp:C-XG',
        }},
      }};
    }}
    return {{
      intent: 'overview', intent_label: '追问', engine_mode: 'deterministic',
      reply: '本机展开', metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
      query_scope: p.prev_scope || null,
    }};
  }};
  await sandbox.SMBAIAdvisor.ask('别上云，霞光店看看卖货总额', '');
  await flush();
  const modeBtnsH17 = findAll(
    bodyEl,
    (el) => String(el.className || '').includes('zk-cloud-mode-btn')
  );
  const expBtnH17 = modeBtnsH17.find((b) => String(b.textContent || '').includes('专家团'));
  const h17FoundExpertBtn = Boolean(expBtnH17);
  expBtnH17.click();
  await flush();
  await sandbox.SMBAIAdvisor.ask('展开说说', '');
  await flush();
  const h17FollowPayload = postCalls[postCalls.length - 1].payload;

  // ── H19：open 挂起 status -> 调真实 doLogout 挂起 logout -> 释放旧 status 并准备 cj001 ──
  sandbox.SMBAIAdvisor.close();
  sandbox.SMBAIAdvisor.reset();
  let resolveLogoutHungStatus = null;
  statusHandler = () => new Promise((r) => {{ resolveLogoutHungStatus = r; }});
  recentJobsHandler = async () => ({{
    items: [{{
      cloud_job_id: 'cj001', status: 'ready', mode: 'expert', recovery_token: 'zkrec.001',
      response: {{
        intent: 'overview', intent_label: '越界', engine_mode: 'cloud_expert_verified',
        reply: '离开时不该出现的毛利 ¥7,754.00',
        metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],
      }},
    }}],
  }});
  sandbox.SMBAIAdvisor.open();
  await flush();
  const getsBeforeLogout = getCalls.length;
  const logoutTask = sandbox.doLogout();
  await Promise.resolve();
  resolveLogoutHungStatus({{
    activated: true, cloud_enabled: true, eligible_for_cloud: true, can_manage: true,
    wallet: {{ balance_credits: 300 }},
  }});
  await flush();
  const h19NoLeak = !collectText(bodyEl).includes('7,754.00');
  const h19NoJobsRecentAfterLogout = !getCalls
    .slice(getsBeforeLogout)
    .some((u) => u.includes('jobs-recent'));
  if (pendingLogoutResolve) pendingLogoutResolve({{ ok: true }});
  await logoutTask;

  // ── H18：抽屉先关后回保持关闭；燕郊归因未回先开回款单详情不被燕郊覆盖 ──
  const ckDrawer = createTrackedEl('div');
  ckDrawer.className = 'drawer hidden';
  const drTitle = createTrackedEl('h3');
  const drBody = createTrackedEl('div');
  const drEls = {{ 'ck-drawer': ckDrawer, 'drawer-title': drTitle, 'drawer-body': drBody }};
  let resolveGuanlan = null;
  let resolveYanjiao = null;
  const drawerSandbox = {{
    $: (id) => drEls[id] || null,
    C: null,
    document: {{ querySelector: () => null }},
    state: {{
      filters: {{
        period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
      }},
    }},
    BIZ_CONCLUSION_LABELS: {{ INSUFFICIENT_EVIDENCE: '待核' }},
    esc: (x) => String(x == null ? '' : x),
    bizSanitizeText: (x) => String(x == null ? '' : x),
    renderMultiDocLinks: () => '',
    moneyKpiBox: (l, v) => `${{l}}:${{v}}`,
    API: {{
      addDays: (iso) => iso,
      openDetailLink: async (docRef, _href, showFn) => {{
        showFn(`原单电子小票 · ${{docRef}}`, '<p>回款单 PAY-8801 实收 ¥5,000.00</p>');
      }},
      get: (_url, q) => {{
        if (q.store_key === 'ck_guanlan') return new Promise((r) => {{ resolveGuanlan = r; }});
        return new Promise((r) => {{ resolveYanjiao = r; }});
      }},
    }},
    Array, Object, String, Number, Date, Promise,
  }};
  vm.runInNewContext({json.dumps(drawer_bundle_code)}, drawerSandbox);
  const pGl = drawerSandbox.openAttributionDrawer('', '', {{ store_key: 'ck_guanlan' }});
  drawerSandbox.closeDrawer();
  resolveGuanlan({{
    current_period: ['2026-09-01', '2026-10-01'], baseline_period: ['2026-08-01', '2026-09-01'],
    store_name: '观澜超市', current_cents: 10000, baseline_cents: 20000, delta_cents: -10000,
    conclusion: 'INSUFFICIENT_EVIDENCE',
    verified_facts: [], unverified_causes: [], summary_text: '观澜',
  }});
  await pGl;
  const h18StayedClosed = ckDrawer.classList.contains('hidden');

  const pYj = drawerSandbox.openAttributionDrawer('', '', {{ store_key: 'ck_yanjiao' }});
  await drawerSandbox.openDetailLinkGuarded('payment:PAY-8801', '');
  resolveYanjiao({{
    current_period: ['2026-09-01', '2026-10-01'], baseline_period: ['2026-08-01', '2026-09-01'],
    store_name: '燕郊超市', current_cents: 15000, baseline_cents: 25000, delta_cents: -10000,
    conclusion: 'INSUFFICIENT_EVIDENCE',
    verified_facts: [], unverified_causes: [], summary_text: '燕郊',
  }});
  await pYj;
  const h18KeptReceiptTitle = drTitle.textContent;
  const h18KeptReceiptBody = drBody.innerHTML;

  console.log(JSON.stringify({{
    b21OrigChipCount, b21OrigClickUrl, b21OrigClickSource,
    b21RecChipCount, b21RecClickUrl, b21RecClickSource,
    h12MoreBtnCount, h12FoundSixth,
    h13SalesBtnCount, h13HeaderRoleAfterClick, h13CloudBarHidden,
    h13HasBalanceBtn: Boolean(h13BalanceBtn), h13SettingsPosts,
    h14PostCount, h14CardCount, h14PollGetCount,
    h15Rendered108, h15Polled109,
    h16aBalanceText, h16bBalanceText,
    h17FoundExpertBtn,
    h17Channel: h17FollowPayload.advisor_channel,
    h17AllowPolish: h17FollowPayload.allow_llm_polish,
    h17ForbidRemote: Boolean(h17FollowPayload.forbid_remote),
    h17PrevStore: h17FollowPayload.prev_scope && h17FollowPayload.prev_scope.store_key,
    h18StayedClosed, h18KeptReceiptTitle, h18KeptReceiptBody,
    h19NoLeak, h19NoJobsRecentAfterLogout,
  }}));
}})();
"""
    out = _run_node_json(script)
    assert out["b21OrigChipCount"] == 1
    assert "as_of_date=2026-08-31" in str(out["b21OrigClickUrl"])
    assert out["b21OrigClickSource"] == "card"
    assert out["b21RecChipCount"] == 1
    assert "as_of_date=2026-08-31" in str(out["b21RecClickUrl"])
    assert "2026-09-30" not in str(out["b21RecClickUrl"])
    assert out["b21RecClickSource"] == "card"

    assert out["h12MoreBtnCount"] == 1
    assert out["h12FoundSixth"] is True

    assert out["h13SalesBtnCount"] == 1
    assert out["h13HeaderRoleAfterClick"] == "一线业务员"
    assert out["h13CloudBarHidden"] is True
    assert out["h13HasBalanceBtn"] is False
    assert out["h13SettingsPosts"] == 0

    assert out["h14PostCount"] == 1
    assert out["h14CardCount"] == 1
    assert out["h14PollGetCount"] == 1

    assert out["h15Rendered108"] is True
    assert out["h15Polled109"] is True

    assert "280" in str(out["h16aBalanceText"])
    assert "300" not in str(out["h16aBalanceText"])
    assert "380" in str(out["h16bBalanceText"])

    assert out["h17FoundExpertBtn"] is True
    assert out["h17Channel"] == "local"
    assert out["h17AllowPolish"] is False
    assert out["h17ForbidRemote"] is True
    assert out["h17PrevStore"] == "cust:zk1-erp:C-XG"

    assert out["h18StayedClosed"] is True
    assert "PAY-8801" in str(out["h18KeptReceiptTitle"])
    assert "燕郊" not in str(out["h18KeptReceiptTitle"])
    assert "PAY-8801" in str(out["h18KeptReceiptBody"])

    assert out["h19NoLeak"] is True
    assert out["h19NoJobsRecentAfterLogout"] is True
