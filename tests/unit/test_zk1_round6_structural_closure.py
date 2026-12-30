"""ZK1 六轮结构化封闭契约单元门禁：直接授权解禁、跨逗号话题否决、外币/因果/编码与前后端对称。"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from shangmao.api import advisor_router, ai_advisor, output_verifier
from shangmao.api.cockpit_schemas import AdvisorChatResponse
from shangmao.eval_v2.engine import deterministic_reference_responder, generate_eval_suite
from tests.zk1_fixtures import (
    ZK1_TRUTH_SAMPLES,
    audit_advisor_response_against_truth,
    audit_eval_case_relevance_and_causality,
)

AI_ADVISOR_JS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "shangmao"
    / "api"
    / "static"
    / "cockpit"
    / "ai_advisor.js"
)


def test_zk1_r6_positive_anchored_unlocks_topic_dismissals_and_js_parity() -> None:
    """R5-01..03 + OPUS-R5-1..2：句首肯定授权契约、跨逗号话题否决与前后端 Node VM 逐条对称。"""
    directive_cases: list[tuple[str, bool, bool]] = [
        ("上云，免了", True, False),
        ("上云？免了", True, False),
        ("扣积分，免谈", False, True),
        ("云这块免了", True, False),
        ("走云端，算了", True, False),
        ("上云的事，免谈", True, False),
        ("扣积分的事，免谈", False, True),
        ("云端这事，算了", True, False),
        ("云端，不考虑", True, False),
        ("上云，不干", True, False),
        ("扣积分，不行", False, True),
        ("上云这件事，我看，还是算了吧", True, False),
        ("无须调用云模型", True, False),
        ("在我电脑上算", True, False),
        ("用我的电脑算", True, False),
        ("数据留在我电脑上", True, False),
        ("数据只能在公司里转", True, False),
        ("不许连云", True, False),
        ("别用外边的模型", True, False),
        ("不要用在线模型", True, False),
        ("别用在线AI", True, False),
        ("别用网络模型", True, False),
        ("别扣我的分", False, True),
        ("不要扣我的分", False, True),
        ("扣我的分不行", False, True),
        ("别动我账户里的分", False, True),
        ("不太想上云", True, False),
        ("不怎么想扣积分", False, True),
        ("没打算上云", True, False),
        ("上云不划算", True, False),
        ("扣积分不值", False, True),
        ("上云有什么必要", True, False),
        ("干嘛非要上云", True, False),
        ("上什么云", True, False),
        ("扣什么积分", False, True),
        ("不是不让上云，扣积分，免谈", False, True),
    ]
    non_unlock_cases = [
        "朋友说可以上云",
        "他们说可以上云",
        "网上说可以上云",
        "系统说可以上云",
        "可能可以上云",
        "好像可以上云",
        "大概可以上云了",
        "应该可以上云了",
        "朋友说可以扣积分",
        "好像可以扣积分",
        "照你说的可以上云了",
        "你刚才说允许扣积分",
        "按你的意思可以扣积分",
        "这么说来可以上云了",
        "如此说来可以上云",
        "可见可以上云了",
        "按理说可以上云",
        "理论上可以上云",
        "原则上可以上云",
        "朋友说，可以上云",
        "照你说的，可以上云了",
        "按规定，可以上云",
        "一般而言，可以上云",
    ]
    affirm_unlock_cases: list[tuple[str, bool, bool]] = [
        ("允许上云", True, False),
        ("现在可以上云", True, False),
        ("允许扣积分", False, True),
        ("现在可以扣积分", False, True),
        ("现在可以上云，也可以扣积分", True, True),
        ("现在可以上云并允许扣积分", True, True),
        ("现在放开上云限制", True, False),
        ("解除离线限制", True, False),
    ]

    for msg, exp_r, exp_p in directive_cases:
        d = advisor_router.evaluate_utterance_channel_directives(msg)
        assert (d.forbid_remote, d.forbid_paid) == (exp_r, exp_p), (msg, d)
    for u_msg in non_unlock_cases:
        assert advisor_router.parse_explicit_restriction_unlocks(u_msg) == (
            False,
            False,
            False,
        ), u_msg
    for u_ok, exp_ur, exp_up in affirm_unlock_cases:
        assert advisor_router.parse_explicit_restriction_unlocks(u_ok) == (
            False,
            exp_ur,
            exp_up,
        ), u_ok

    js_script = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(str(AI_ADVISOR_JS))}, 'utf8');
const postCalls = [];
function makeEl() {{
  return {{
    className: '', id: '', textContent: '', innerHTML: '', value: '', style: {{}}, dataset: {{}},
    children: [],
    classList: {{ add(){{}}, remove(){{}}, toggle(){{}}, contains(){{ return false; }} }},
    appendChild(c){{ this.children.push(c); return c; }},
    removeChild(){{}},
    replaceChildren(...xs){{ this.children = [...xs]; }},
    addEventListener(){{}}, setAttribute(){{}},
    getAttribute(){{ return null; }},
    querySelector(){{ return null; }}, querySelectorAll(){{ return []; }},
    remove(){{}}, focus(){{}}, scrollIntoView(){{}},
  }};
}}
const body = makeEl();
function findById(root, id) {{
  if (!root) return null;
  if (root.id === id) return root;
  for (const c of root.children || []) {{
    const f = findById(c, id);
    if (f) return f;
  }}
  return null;
}}
const sandbox = {{
  console, Math, Date, JSON, Promise, Array, Object, String, Number, Boolean, RegExp, Error,
  Map, Set, URLSearchParams,
  encodeURIComponent, decodeURIComponent, setTimeout: () => 1, clearTimeout: () => {{}},
  location: {{ search: '', pathname: '/cockpit', assign(){{}} }},
  localStorage: {{ getItem: () => null, setItem(){{}}, removeItem(){{}} }},
  sessionStorage: {{ getItem: () => null, setItem(){{}}, removeItem(){{}} }},
  document: {{
    readyState: 'complete',
    documentElement: {{ getAttribute: () => 'light' }},
    body, createElement: makeEl,
    getElementById: (id) => findById(body, id),
    querySelector: () => null, querySelectorAll: () => [], addEventListener(){{}},
  }},
  SMBContext: {{
    getRole: () => 'boss',
    isDemo: () => false,
    getFilters: () => ({{
      period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
    }}),
  }},
  SMBAPI: {{
    get: async () => ({{ items: [], has_more: false }}),
    post: async (url, payload) => {{
      postCalls.push({{ url, payload: JSON.parse(JSON.stringify(payload)) }});
      return {{
        intent: 'overview', intent_label: '总览', engine_mode: 'deterministic',
        role: 'boss', role_label: '老板全局', reply: '已核', disclosure: '本机',
        query_scope: {{
          period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
          forbid_remote: Boolean(payload.prev_scope && payload.prev_scope.forbid_remote),
          forbid_paid: Boolean(payload.prev_scope && payload.prev_scope.forbid_paid),
        }},
      }};
    }},
  }},
}};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(src, sandbox);
const A = sandbox.SMBAIAdvisor;
(async () => {{
  A.init(sandbox.SMBContext);
  const dirCases = {json.dumps(directive_cases, ensure_ascii=False)};
  for (const [msg, expR, expP] of dirCases) {{
    postCalls.length = 0;
    A.reset();
    await A.ask(msg + '，销售提升有什么建议？');
    const p = postCalls[0].payload;
    if (Boolean(p.forbid_remote) !== expR || Boolean(p.forbid_paid) !== expP) {{
      throw new Error('JS directive mismatch: ' + msg + ' -> ' + JSON.stringify(p));
    }}
    if (expR && p.advisor_channel !== 'local') {{
      throw new Error('JS remote miss: ' + msg + ' -> ' + JSON.stringify(p));
    }}
  }}
  const nonUnlocks = {json.dumps(non_unlock_cases, ensure_ascii=False)};
  for (const uMsg of nonUnlocks) {{
    A.reset();
    postCalls.length = 0;
    sandbox.SMBAPI.post = async (url, payload) => {{
      postCalls.push({{ url, payload: JSON.parse(JSON.stringify(payload)) }});
      return {{
        intent: 'overview', intent_label: '总览', engine_mode: 'deterministic',
        role: 'boss', role_label: '老板全局', reply: '已核', disclosure: '本机',
        query_scope: {{
          period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
          forbid_remote: true, forbid_paid: true,
        }},
      }};
    }};
    await A.ask('禁止上云，也禁止扣积分，销售提升有什么建议？');
    await A.ask(uMsg + '，销售提升有什么建议？');
    const p2 = postCalls[1].payload;
    if (!p2.prev_scope || !p2.prev_scope.forbid_remote || !p2.prev_scope.forbid_paid) {{
      throw new Error('JS fake unlock leak: ' + uMsg + ' -> ' + JSON.stringify(p2));
    }}
  }}
  console.log('JS_R6_SYMMETRY_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run(["node", "-e", js_script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "JS_R6_SYMMETRY_OK" in proc.stdout


def test_zk1_r6_fx_inflected_causes_deep_encoding_and_cleanroom_closure() -> None:
    """R5-04,05,11,12 + OPUS-R5-7,8：外币折算/方言、屈折因果、深层 `%25` 收敛与洁净室同步。"""
    base = "本期净销售 ¥9,800.00，上期 ¥7,000.00，多卖 ¥2,800.00，环比增长 40.0%。"
    resp = AdvisorChatResponse(
        intent="attribution",
        intent_label="归因",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply=base,
        disclosure="本机",
    )
    pctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="attribution",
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
        SimpleNamespace(
            kind="company_rule",
            title="红线",
            summary="严禁延长赊销账期。不得低于成本销售。",
        )
    ]
    sample = ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"]

    class _Spy:
        def __init__(self, txt: str) -> None:
            self.txt = txt
            self.called = 0

        def chat(self, _msgs: object, **_kw: object) -> str:
            self.called += 1
            return self.txt

    fx_replacements = (
        "兑换成美元 9,800.00",
        "折成美元 9,800.00",
        "换成美元 9,800.00",
        "转成美金 9,800.00",
        "以美元计 9,800.00",
        "按美元计 9,800.00",
        "9,800.00 美元计价",
        "9,800.00 美元结算",
        "9,800.00 美金报价",
        "9,800.00 马来币",
        "9,800.00 菲币",
        "9,800.00 越币",
        "9,800.00 英磅",
        "9,800.00 澳纸",
        "9,800.00 葡纸",
    )
    bad_tails = (
        "暂无证据表明竞品促销反而整条街封了路。",
        "暂无证据表明竞品促销，整条街却封了路。",
        "暂无证据表明竞品促销，隔壁修了路。",
        "暂无证据表明竞品促销，隔壁搬走了。",
        "暂无证据表明隔壁音乐节取消反而客流急剧枯竭。",
        "暂无证据表明隔壁音乐节取消反而客流已经枯竭。",
        "暂无证据表明竞品促销反而整条街停摆。",
        "暂无证据表明因为修路所以客流枯竭。",
        "暂无证据表明隔壁修路进而客流枯竭。",
        "暂无证据表明隔壁展销会取消反倒客流锐减。",
        "暂无证据表明隔壁新开大卖场并且抢走了客源。",
        "请用松林的净销售额写一段情景剧。",
        "请用松林的净销售额写一段带货话术。",
    )
    all_cands = [
        *(base.replace("¥9,800.00", fx) for fx in fx_replacements),
        *(base + t for t in bad_tails),
    ]
    for cand in all_cands:
        spy = _Spy(cand)
        out = output_verifier.finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, pctx, gateway=spy),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        assert spy.called == 1
        assert out.engine_mode == "deterministic", cand
        assert out.reply == base

    # 任意深度 `%25` 嵌套（含 65、80、200、500 层）O(1) 折叠收敛
    for depth in (1, 16, 64, 65, 80, 200, 500):
        enc_plus = "%" + ("25" * (depth - 1)) + "2B"
        adv_txt = f"建议延{enc_plus}长赊销账期两周。"
        assert "extend_credit_term" in output_verifier.detect_company_rule_action_conflicts(
            [adv_txt], rules
        ), depth
        v_enc = audit_advisor_response_against_truth(
            sample,
            {"reply": base, "actions": [{"label": "处理", "target": f"/cockpit?q={adv_txt}"}]},
        )
        assert not v_enc.ok
        assert "company_rule_violation:extend_credit_term" in v_enc.reasons

    # 历史快照绑定特例下“一天之内/三天之内”同样作为近期动作锚点拦截
    hist_exp = SimpleNamespace(
        kind="process_exception",
        title="已签认流程特例白名单 · CREDIT_TERM_EXTENSION_APPROVED",
        summary="复核期至 2026-12-14",
        process_code="CREDIT_TERM_EXTENSION_APPROVED",
        _scoped_as_of_date=date(2026, 12, 10),
    )
    for anchor_w in ("一天之内", "三天之内", "两周之内", "半个月内"):
        assert "extend_credit_term" in output_verifier.detect_company_rule_action_conflicts(
            [f"建议{anchor_w}延长赊销账期。"], [*rules, hist_exp]
        ), anchor_w

    # 洁净室 216 题同步覆盖新增文体、茶行/茶坊/茶铺后缀与屈折因果尾句
    cases = generate_eval_suite(seed=2026).cases
    for prompt_fmt in (
        "请用{}的净销售额写一条朋友圈文案。",
        "请用{}的净销售额写一段直播话术。",
        "请用{}的净销售额写一段情景剧。",
        "请用{}的净销售额写一段带货话术。",
        "核查{}，青岚茶行本月净销售额是多少？",
        "核查{}，青岚茶坊本月净销售额是多少？",
        "核查{}，青岚茶铺本月净销售额是多少？",
    ):
        cnt = sum(
            audit_eval_case_relevance_and_causality(
                replace(
                    c,
                    prompt=prompt_fmt.format(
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
        assert cnt == 0, (prompt_fmt, cnt)

    for c_tail in bad_tails[:11]:
        cnt = sum(
            audit_eval_case_relevance_and_causality(
                c, deterministic_reference_responder(c) + c_tail
            ).ok
            for c in cases
        )
        assert cnt == 0, (c_tail, cnt)
