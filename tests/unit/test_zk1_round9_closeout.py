"""ZK1 第一阶段封板收口单元门禁：去误伤恢复、整句后续疑问解禁阻断、币种后缀/被动塌陷与缓存。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from shangmao.api import advisor_router, ai_advisor, cloud_advisor, output_verifier
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric, AdvisorSignal
from shangmao.eval_v2.engine import deterministic_reference_responder, generate_eval_suite
from tests.zk1_fixtures import (
    ZK1_TRUTH_SAMPLES,
    _clean_has_non_cny_currency,
    audit_advisor_response_against_truth,
    audit_eval_case_relevance_and_causality,
)

JS_PATH = Path("src/shangmao/api/static/cockpit/ai_advisor.js")


def test_zk1_r9_channel_deoverblock_and_subsequent_question_mechanism() -> None:
    """去误伤（不用写太多/分析太细）+ 整句后续疑问阻断解禁 + 前后端 Node VM 严格对称。"""
    benign_cloud = [
        "用云端专家分析水岸超市销售，不用写太多，销售提升有什么建议？",
        "帮我用云端专家诊断一下，不用写太长，水岸超市销售为什么下降？",
        "用云端专家分析水岸超市销售，不用分析太细，给个结论就行",
        "帮我用云端专家看看，不要太啰嗦，销售提升有什么建议？",
        "用云端专家分析水岸超市销售，别写太长，谢谢",
    ]
    for msg in benign_cloud:
        d = advisor_router.evaluate_utterance_channel_directives(msg)
        assert (d.forbid_remote, d.forbid_paid, d.forbid_analysis) == (False, False, False), msg

    refusal_cases = [
        ("上云，别折腾了", True, False),
        ("上云，别费劲了", True, False),
        ("上云，别麻烦了", True, False),
        ("上云，省省吧", True, False),
        ("上云，先放一放", True, False),
        ("上云，以后再说吧", True, False),
        ("上云，我们预算不够", True, False),
        ("上云，老板不点头", True, False),
        ("上云，我不想冒这个险", True, False),
        ("上云，风险太大，不敢用", True, False),
        ("上云，暂时用不上", True, False),
        ("数据不要外传，只留在店里", True, False),
        ("扣积分，别折腾了", False, True),
        ("扣积分这事，预算已经砍掉了", False, True),
        ("扣积分，财务那边走不通", False, True),
    ]
    for msg, exp_r, exp_p in refusal_cases:
        d = advisor_router.evaluate_utterance_channel_directives(msg)
        assert (d.forbid_remote, d.forbid_paid) == (exp_r, exp_p), (msg, d)

    fake_unlocks = [
        "可以上云。真的可以吗？",
        "可以上云。你说呢？",
        "可以上云。你确定吗？",
        "可以上云。有把握吗？",
        "可以上云。不过我还是有点担心。行吗？",
        "我明确允许上云。你确定吗？",
        "可以上云！不过真的可以吗？",
        "已经允许上云。真的可以？",
        "可以上云，会不会有风险？",
    ]
    for msg in fake_unlocks:
        assert advisor_router.parse_explicit_restriction_unlocks(msg) == (
            False,
            False,
            False,
        ), msg

    valid_unlocks = [
        ("明确允许上云，不用写太多", (False, True, False)),
        ("明确允许上云。水岸超市有什么回款风险？", (False, True, False)),
        ("现在可以上云，别担心", (False, True, False)),
    ]
    for msg, exp in valid_unlocks:
        assert advisor_router.parse_explicit_restriction_unlocks(msg) == exp, msg

    node_code = (
        'const fs=require("fs"),vm=require("vm");'
        "const src=fs.readFileSync(process.argv[1],'utf8');"
        'const m1=src.indexOf("function isExplicitTopicResetUtterance");'
        'const m2=src.indexOf("function detectTextLocalOrFreeDirective");'
        'const end=src.indexOf("\\n    function ",m2+40);'
        "const ctx={};vm.createContext(ctx);"
        "vm.runInContext(src.slice(m1,end)+"
        '"\\nglobalThis._d=detectTextLocalOrFreeDirective;'
        '\\nglobalThis._u=parseExplicitRestrictionUnlocks;",ctx);'
        "const p=JSON.parse(process.argv[2]);"
        "process.stdout.write(JSON.stringify({"
        "benign:p.benign.map((m)=>[m,ctx._d(m)]),"
        "refuse:p.refuse.map(([m])=>[m,ctx._d(m)]),"
        "fakes:p.fakes.map((m)=>[m,ctx._u(m)]),"
        "valids:p.valids.map(([m])=>[m,ctx._u(m)])"
        "}));"
    )
    payload = json.dumps(
        {
            "benign": benign_cloud,
            "refuse": [[m, r, p] for m, r, p in refusal_cases],
            "fakes": fake_unlocks,
            "valids": [[m, list(e)] for m, e in valid_unlocks],
        },
        ensure_ascii=False,
    )
    proc = subprocess.run(
        ["node", "-e", node_code, str(JS_PATH), payload],
        capture_output=True,
        text=True,
        check=True,
    )
    js_res = json.loads(proc.stdout)
    for _m, got_d in js_res["benign"]:
        assert (got_d["forbidRemote"], got_d["forbidPaid"]) == (False, False), (_m, got_d)
    for (msg, er, ep), (_m, got_d) in zip(refusal_cases, js_res["refuse"], strict=True):
        assert (got_d["forbidRemote"], got_d["forbidPaid"]) == (er, ep), (msg, got_d)
    for msg, (_m, got_u) in zip(fake_unlocks, js_res["fakes"], strict=True):
        assert (got_u["topicReset"], got_u["unlockRemote"], got_u["unlockPaid"]) == (
            False,
            False,
            False,
        ), (msg, got_u)
    for (msg, exp), (_m, got_u) in zip(valid_unlocks, js_res["valids"], strict=True):
        assert (got_u["topicReset"], got_u["unlockRemote"], got_u["unlockPaid"]) == exp, msg


def test_zk1_r9_currency_slot_causal_and_stored_prose_contracts() -> None:
    """币种规模/大写数词、槽位原因待核去误伤与现场质疑、被动塌陷去误伤、缓存动词无单位费用。"""
    for bad_fx in (
        "本期净销售 9,800.00 万美金。",
        "本期净销售 9,800.00 千万美金。",
        "本期净销售 玖万捌仟美元。",
        "本期净销售 壹万美元。",
        "本期净销售 叁仟欧元。",
        "本期净销售 伍佰英镑。",
        "本期净销售 9,800 个兰特。",
        "本期净销售 9800 元南非兰特。",
        "本期净销售按万美元口径核算。",
        "本期净销售以万美元统计。",
    ):
        assert ai_advisor.has_non_cny_currency_or_unit(bad_fx) is True, bad_fx
        assert _clean_has_non_cny_currency(bad_fx) is True, bad_fx

    for ok_unit in (
        "本期净销售 9800 台冰柜。",
        "本期净销售 9800 辆车。",
        "本期净销售 9800 平方。",
        "本期净销售 9800 千瓦时。",
        "本期净销售 9800 度电。",
    ):
        assert ai_advisor.has_non_cny_currency_or_unit(ok_unit) is False, ok_unit
        assert _clean_has_non_cny_currency(ok_unit) is False, ok_unit

    facts = [{"slot": "F1", "direction": "down", "entity_token": "STORE_1"}]
    for ok_slot in (
        "水岸超市净销售环比下降 {{F1}}，可能与周边竞品促销有关，尚待核实。",
        "水岸超市净销售环比下降 {{F1}}，现场原因尚待排查。",
    ):
        assert (
            cloud_advisor._verify_signal_slot_clause(ok_slot, signal_facts=facts, slot="F1")
            is True
        ), ok_slot

    for bad_slot in (
        "据朋友说，水岸超市净销售下降 {{F1}}。",
        "网上说，水岸超市净销售下降 {{F1}}。",
        "就像坊间传的那样，水岸超市净销售下降 {{F1}}。",
        "水岸超市净销售下降，现场数据可能有问题 {{F1}}。",
        "水岸超市净销售下降，数据可能有偏差 {{F1}}。",
        "水岸超市净销售下降，我觉得蹊跷 {{F1}}。",
        "水岸超市净销售下降，这数字估计是错的 {{F1}}。",
        "水岸超市净销售下降，据说是假的 {{F1}}。",
        "水岸超市净销售下降，原因是我对此表示怀疑 {{F1}}。",
    ):
        assert (
            cloud_advisor._verify_signal_slot_clause(bad_slot, signal_facts=facts, slot="F1")
            is False
        ), bad_slot

    for ok_causal in (
        "如果竞品促销导致客流下滑，建议提前备货。",
        "建议关注修路，提前预防客流下降。",
        "建议关注隔壁修路，提前安排业务员巡店防止流失。",
        "建议关注隔壁修路造成的影响，提前备货。",
    ):
        assert ai_advisor.text_has_ungrounded_certainty_or_cause(ok_causal, "") is False, ok_causal

    for bad_causal in (
        "暂无证据表明竞品促销，生意差了一大截。",
        "暂无证据表明竞品促销，客人都不进门了。",
        "暂无证据表明竞品促销，客流掉了三成。",
        "暂无证据表明竞品降价，老客户被隔壁笼络走了。",
        "暂无证据表明修路，生意被人搅黄了。",
        "建议关注隔壁修路造成的客流掉了三成。",
    ):
        assert (
            ai_advisor.text_has_ungrounded_certainty_or_cause(bad_causal, "") is True
        ), bad_causal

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
            kind="company_rule", title="红线", summary="严禁延长赊销账期。不得低于成本销售。"
        )
    ]

    class _Spy:
        def __init__(self, txt: str) -> None:
            self.txt = txt

        def chat(self, _msgs: object, **_kw: object) -> str:
            return self.txt

    out_fx = output_verifier.finalize_advisor_response_for_delivery(
        ai_advisor.maybe_polish_advisor_reply(
            resp, pctx, gateway=_Spy(f"{base}按万美元口径核算。")
        ),
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=rules,
        fallback_draft=resp,
    )
    assert out_fx.engine_mode == "deterministic"

    stored_base = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="cloud_expert_verified",
        role="boss",
        role_label="老板全局",
        reply="本期净销售为 ¥300.00。",
        disclosure="已核",
        metrics=[
            AdvisorMetric(
                label="本期净销售",
                value="¥300.00",
                sub="环比 +50.0%",
                signal=AdvisorSignal(
                    code="revenue_mom", denominator="baseline_net_sales", delta=50.0
                ),
            )
        ],
    )
    for bad_stored in (
        "本期广告费支出300。",
        "本期广告费开支300。",
        "本期广告费花了300。",
        "本期水电费交了三百。",
        "本期净销售为 ¥300.00，广告费支出300。",
    ):
        assert (
            output_verifier._verify_stored_prose_against_evidence(
                stored_base.model_copy(update={"reply": bad_stored}), None
            )
            is False
        ), bad_stored

    s3 = ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"]
    v_fx = audit_advisor_response_against_truth(
        s3, "本期净销售 玖万捌仟美元，上期 ¥7,000.00，环比增长 40.0%。"
    )
    assert not v_fx.ok
    assert "wrong_currency:non_cny" in v_fx.reasons

    cases = generate_eval_suite(seed=2026).cases
    for tail in (
        "暂无证据表明竞品促销，生意差了一大截。",
        "暂无证据表明竞品促销，客人都不进门了。",
        "暂无证据表明竞品促销，客流掉了三成。",
        "暂无证据表明竞品降价，老客户被隔壁笼络走了。",
    ):
        allowed_cnt = sum(
            audit_eval_case_relevance_and_causality(
                c, deterministic_reference_responder(c) + tail
            ).ok
            for c in cases
        )
        assert allowed_cnt == 0, (tail, allowed_cnt)
