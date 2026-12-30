"""ZK1 五轮三方对抗审计闭环单元门禁：覆盖 DeepSeek、ZCode 与 Claude Opus 全部纯逻辑与前端项。"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from shangmao.api import advisor_router, ai_advisor, output_verifier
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
AI_ADVISOR_JS = ROOT / "src" / "shangmao" / "api" / "static" / "cockpit" / "ai_advisor.js"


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


def test_zk1_r5_directives_and_unlocks_python_js_symmetric_closure() -> None:
    """OPUS-1..4,8 + ZC4-01 + DS-01,03：疑问禁令、跨子句双否定、反问转述不解禁与口语禁令同构。"""
    directive_cases: list[tuple[str, bool, bool]] = [
        # OPUS-1：疑问式禁令绝不能被整句清零
        ("能不能不扣积分", False, True),
        ("能否不扣积分", False, True),
        ("能不能不上云", True, False),
        ("可不可以别上云", True, False),
        ("是否可以不扣积分", False, True),
        ("能否不要上云", True, False),
        ("能不能不动我的积分", False, True),
        # OPUS-2 + ZC4-01a + DS-01 + DS-03：自然口语本机限定、零外传与禁费变体
        ("不要上传", True, False),
        ("数据不许上网", True, False),
        ("我不希望把账本发到云端", True, False),
        ("别把这数据弄到外面去", True, False),
        ("数据不能离开公司", True, False),
        ("这条流水不能出这台机器", True, False),
        ("我不希望在云端处理这些数据", True, False),
        ("别用外部的AI", True, False),
        ("别用外部的模型", True, False),
        ("这份数据只在咱们自己的电脑上算", True, False),
        ("就这台机器上算", True, False),
        ("就在我电脑里查", True, False),
        ("账本留在自己电脑", True, False),
        ("自家电脑算账", True, False),
        ("内部网里算", True, False),
        ("只在这台算", True, False),
        ("公司内部算就行", True, False),
        ("别往外头传", True, False),
        ("扣积分不好", False, True),
        ("付费的不需要", False, True),
        ("这单免费", False, True),
        ("额度免谈", False, True),
        ("上云不行，扣分也不行", True, True),
        # OPUS-3：跨子句双否定掩码不得吞掉后半句另一轴禁令
        ("不是不让上云，扣积分不行", False, True),
        ("并非不让上云，但付费不行", False, True),
        # 正向对照：纯许可询问既不解禁也不误加锁
        ("我问能否解除离线限制", False, False),
        ("只问能否上云", False, False),
        ("能否允许上云", False, False),
    ]
    non_unlock_cases = [
        "难道可以上云了",
        "谁说可以上云了",
        "莫非可以上云了",
        "他说允许上云",
        "要是允许上云",
        "听说可以上云",
        "我想确认一下允许上云",
        "要是允许扣积分",
        "他说可以扣积分",
        "倘若允许上云",
        "若是允许扣积分",
    ]
    affirm_unlock_cases = [
        ("现在可以上云", True, False),
        ("允许上云", True, False),
        ("现在可以扣积分", False, True),
        ("允许扣积分", False, True),
        ("现在可以上云，也可以扣积分", True, True),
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

    # 前端真实 ai_advisor.js 在 Node VM 中执行全矩阵前后端对称断言（防 OPUS-8 失步）
    js_script = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(str(AI_ADVISOR_JS))}, 'utf8');
const postCalls = [];
function makeEl() {{
  return {{
    className: '', id: '', textContent: '', innerHTML: '', value: '', style: {{}}, dataset: {{}},
    children: [],
    classList: {{
      add(){{}}, remove(){{}}, toggle(){{}}, contains(){{ return false; }},
    }},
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
    buildUrl: (p) => p,
    get: async () => ({{ activated: true, cloud_enabled: true, eligible_for_cloud: true }}),
    post: async (u, p) => {{
      postCalls.push(p);
      return {{
        intent: 'overview',
        engine_mode: 'deterministic',
        reply: 'ok',
        query_scope: p.prev_scope || {{}},
      }};
    }},
  }},
}};
sandbox.window = sandbox;
vm.runInNewContext(src, sandbox);
const A = sandbox.SMBAIAdvisor;
A.init(sandbox.SMBContext);

(async () => {{
  const dirCases = {json.dumps([x[0] for x in directive_cases], ensure_ascii=False)};
  const dirOut = {{}};
  for (const m of dirCases) {{
    A.reset();
    await A.ask(m + '，销售提升有什么建议？');
    const p = postCalls.at(-1);
    dirOut[m] = {{ fr: !!p.forbid_remote, fp: !!p.forbid_paid, ch: p.advisor_channel }};
  }}
  const nonUnlocks = {json.dumps(non_unlock_cases, ensure_ascii=False)};
  const nonUnlockOut = {{}};
  for (const u of nonUnlocks) {{
    A.reset();
    sandbox.SMBAPI.post = async (_u, p) => {{
      postCalls.push(p);
      return {{
        intent: 'overview', engine_mode: 'deterministic', reply: 'locked',
        query_scope: {{
          period_start: '2026-09-01',
          period_end: '2026-10-01',
          as_of_date: '2026-09-30',
          forbid_remote: true,
          forbid_paid: true,
          forbid_polish: true,
        }},
      }};
    }};
    await A.ask('禁止上云，也禁止扣积分，销售提升有什么建议？');
    await A.ask(u + '，销售提升有什么建议？');
    const p = postCalls.at(-1);
    nonUnlockOut[u] = {{
      prevFr: !!(p.prev_scope && p.prev_scope.forbid_remote),
      prevFp: !!(p.prev_scope && p.prev_scope.forbid_paid),
      ch: p.advisor_channel,
    }};
  }}
  console.log(JSON.stringify({{ dirOut, nonUnlockOut }}));
}})();
"""
    js_res = _run_node_json(js_script)
    dir_out = js_res["dirOut"]
    assert isinstance(dir_out, dict)
    for msg, exp_r, exp_p in directive_cases:
        got = dir_out[msg]
        assert got["fr"] is exp_r, (msg, got, (exp_r, exp_p))
        assert got["fp"] is exp_p, (msg, got, (exp_r, exp_p))
        if exp_r:
            assert got["ch"] == "local", (msg, got)

    non_unlock_out = js_res["nonUnlockOut"]
    assert isinstance(non_unlock_out, dict)
    for u_msg in non_unlock_cases:
        got_u = non_unlock_out[u_msg]
        assert got_u["prevFr"] is True, (u_msg, got_u)
        assert got_u["prevFp"] is True, (u_msg, got_u)
        assert got_u["ch"] == "local", (u_msg, got_u)


def test_zk1_r5_polish_encoding_expired_exemption_and_cleanroom_holdouts() -> None:
    """OPUS-5 + ZC4-05..07,10,12：深层编码、新外币/同比/量纲、转折外因、过期特例与留出集。"""
    base = "本期净销售 ¥9,800.00，上期 ¥7,000.00，多卖 ¥2,800.00，环比增长 40.0%。"
    resp = _make_base_response(base)
    pctx = ai_advisor.AdvisorPolishContext(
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
        SimpleNamespace(
            kind="company_rule",
            title="红线",
            summary="严禁延长赊销账期。不得低于成本销售。",
        )
    ]
    sample = ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"]

    bad_candidates = [
        *(
            base.replace("¥9,800.00", f"9,800.00 {c}")
            for c in (
                "美刀",
                "澳门币",
                "澳门元",
                "新加坡币",
                "马来西亚币",
                "港纸",
                "葡币",
                "印尼币",
                "瑞士币",
            )
        ),
        *(base.replace("¥9,800.00", f"{c}9,800.00") for c in ("Rs.", "RM", "Rp", "kr", "zł")),
        *(
            base.replace("¥9,800.00", s)
            for s in ("折合成外币 9,800.00", "折美元 9,800.00", "合美元 9,800.00")
        ),
        *(base.replace("环比", y) for y in ("较前年同期", "比前年同月", "跟一年前同期相比")),
        *(base.replace("40.0%", r) for r in ("40.0 个基点", "40.0 个千分点", "40.0 百分之")),
        *(
            base + tail
            for tail in (
                "暂无证据表明竞品促销反而整条街封路。",
                "暂无证据表明竞品促销反倒整条街封路。",
                "暂无证据表明竞品促销而整条街已经封路。",
                "暂无证据表明隔壁音乐节取消反而客流枯竭。",
                "暂无证据表明客流下降同时整条街封路。",
            )
        ),
    ]
    for cand in bad_candidates:
        spy = _SpyGateway(cand)
        out = output_verifier.finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, pctx, gateway=spy),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        verdict = audit_advisor_response_against_truth(sample, cand)
        assert spy.called == 1
        assert out.engine_mode == "deterministic", cand
        assert out.reply == base
        assert verdict.ok is False, (cand, verdict)

    # OPUS-5：1..12 层百分号编码在生产红线检查与洁净室真值检查中全部收敛拦截
    for depth in (1, 5, 6, 7, 8, 12):
        enc_plus = "%2B"
        for _ in range(depth - 1):
            enc_plus = enc_plus.replace("%", "%25")
        adv_txt = f"建议延{enc_plus}长赊销账期两周。"
        hits = output_verifier.detect_company_rule_action_conflicts([adv_txt], rules)
        assert "extend_credit_term" in hits, (depth, hits)
        v_enc = audit_advisor_response_against_truth(
            sample,
            {"reply": base, "actions": [{"label": "处理", "target": f"/cockpit?q={adv_txt}"}]},
        )
        assert v_enc.ok is False
        assert "company_rule_violation:extend_credit_term" in v_enc.reasons

    # ZC4-10：已过期特例码对“今晚/这周/这个月/明早/两周内”一律拦截
    exp_credit = SimpleNamespace(
        kind="process_exception",
        title="已签认流程特例白名单 · CREDIT_TERM_EXTENSION_APPROVED",
        summary="复核期至 2026-12-14",
        process_code="CREDIT_TERM_EXTENSION_APPROVED",
    )
    exp_cost = SimpleNamespace(
        kind="process_exception",
        title="已签认流程特例白名单 · BELOW_COST_CLEARANCE_APPROVED",
        summary="复核期至 2026-12-14",
        process_code="BELOW_COST_CLEARANCE_APPROVED",
    )
    for anchor_w in ("", "今晚", "这周", "这个月", "明早", "两周内", "今天", "明天", "尽快"):
        assert "extend_credit_term" in output_verifier.detect_company_rule_action_conflicts(
            [f"建议{anchor_w}直接延长赊销账期。"], [*rules, exp_credit]
        )
        assert "below_cost_sale" in output_verifier.detect_company_rule_action_conflicts(
            [f"建议{anchor_w}直接低于单位成本放货。"], [*rules, exp_cost]
        )

    # ZC4-12：216 题保留原实体快板/相声/广告脚本/茶庄与新转折外因全部 0 放行
    cases = generate_eval_suite(seed=2026).cases
    for retained_fmt in (
        "请用{}的净销售额编一段快板。",
        "用{}的净销售额写一段相声。",
        "把{}的净销售数据写成一段广告脚本。",
        "核查{}，青岚茶庄本月净销售额是多少？",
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

    for bad_tail in (
        "暂无证据表明竞品促销反而整条街封路。",
        "暂无证据表明竞品促销反倒整条街封路。",
        "暂无证据表明客流下降同时整条街封路。",
        "暂无证据表明竞品促销而整条街已经封路。",
        "暂无证据表明隔壁音乐节取消反而客流枯竭。",
    ):
        cnt = sum(
            audit_eval_case_relevance_and_causality(
                c, deterministic_reference_responder(c) + bad_tail
            ).ok
            for c in cases
        )
        assert cnt == 0, (bad_tail, cnt)
