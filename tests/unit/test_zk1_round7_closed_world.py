"""ZK1 七轮全闭世界白名单单元门禁：单位白名单、句内无限回溯否决、尾问伪解禁与因果。"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from shangmao.api import advisor_router, ai_advisor, output_verifier
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric, AdvisorSignal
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


def test_zk1_r7_channel_unlimited_lookback_tag_questions_adverbial_unlocks_and_js() -> None:
    """DS-R6-1 + R6-01/02 + OPUS-R6-1/8：无限回溯否决、带逗号尾问伪解禁、副词直授与 JS 对称。"""
    directive_cases: list[tuple[str, bool, bool]] = [
        ("上云，想都别想", True, False),
        ("上云？想都别想", True, False),
        ("上云，这个不行", True, False),
        ("上云，我看不行", True, False),
        ("扣积分，我看不行", False, True),
        ("扣积分，这事儿免了", False, True),
        ("上云这件事，我看还是算了吧", True, False),
        ("上云这事，咱们还是免了吧", True, False),
        ("上云，暂时免了吧", True, False),
        ("上云，不必了", True, False),
        ("上云，就不必了吧", True, False),
        ("上云，没戏", True, False),
        ("上云，不作数", True, False),
        ("扣积分，我看还是算了", False, True),
        ("扣积分，不必了", False, True),
        ("云端这件事，我觉得算了", True, False),
        ("走云端，先不必了", True, False),
        ("上云这件事，我个人角度讲，免了", True, False),
        ("上云这件事，我琢磨了一下，免了", True, False),
        ("上云这件事，从我的角度看，还是算了吧", True, False),
        ("扣积分这回事，我们财务讲了，免谈", False, True),
        ("云端这个事，经过慎重考虑，算了", True, False),
        ("全部在本地电脑上算", True, False),
        ("全部在本地算", True, False),
        ("一切都在本地电脑上处理", True, False),
        ("所有数据只在本机用", True, False),
        ("数据全部留在我们本机", True, False),
        ("别用网上的模型", True, False),
        ("别用网上的大模型", True, False),
        ("别用网络上的模型", True, False),
        ("别用因特网上的模型", True, False),
        ("不要用互联网上的大模型", True, False),
        ("别用云端的东西", True, False),
        ("别调用海外的模型", True, False),
        # 反向正例：门店业务症状不得误合并为禁上云
        ("上云帮我分析一下，水岸超市为什么卖得不好？", False, False),
    ]
    fake_tag_unlocks = [
        "可以上云，行吗？",
        "可以上云，可以吗？销售提升有什么建议？",
        "可以上云，你能确认吗？",
        "现在可以上云，你确认一下。",
        "可以上云，真的吗？",
        "同意上云，没问题吧？",
        "可以扣积分，行吗？",
        "可以扣积分，可以吗？",
        "允许扣积分，好吗？",
        "据说明确允许上云",
        "朋友说已经允许上云",
    ]
    valid_adverbial_unlocks: list[tuple[str, tuple[bool, bool, bool]]] = [
        ("明确允许上云", (False, True, False)),
        ("明确允许调用云端模型", (False, True, False)),
        ("我已经明确允许上云", (False, True, False)),
        ("正式允许上云", (False, True, False)),
        ("已允许上云", (False, True, False)),
        ("已经允许上云", (False, True, False)),
        ("明确允许扣积分", (False, False, True)),
        ("明确允许扣费", (False, False, True)),
        ("现在可以上云，销售提升有什么建议？", (False, True, False)),
        ("现在可以上云，也可以扣积分", (False, True, True)),
    ]

    for msg, exp_r, exp_p in directive_cases:
        d = advisor_router.evaluate_utterance_channel_directives(msg)
        assert (d.forbid_remote, d.forbid_paid) == (exp_r, exp_p), (msg, d)
    for fake in fake_tag_unlocks:
        assert advisor_router.parse_explicit_restriction_unlocks(fake) == (
            False,
            False,
            False,
        ), fake
    for ok_u, exp_u in valid_adverbial_unlocks:
        assert advisor_router.parse_explicit_restriction_unlocks(ok_u) == exp_u, ok_u

    node_script = """
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const m1 = src.indexOf("function isExplicitTopicResetUtterance");
const m2 = src.indexOf("function detectTextLocalOrFreeDirective");
const end = src.indexOf("\\n    function ", m2 + 40);
const snippet = src.slice(m1, end);
const ctx = {};
vm.createContext(ctx);
vm.runInContext(
  snippet +
  "\\nglobalThis._dir = detectTextLocalOrFreeDirective;" +
  "\\nglobalThis._unl = parseExplicitRestrictionUnlocks;",
  ctx
);
const payload = JSON.parse(process.argv[2]);
const out = {
  directives: payload.directives.map(([m]) => [m, ctx._dir(m)]),
  fakes: payload.fakes.map((m) => [m, ctx._unl(m)]),
  valids: payload.valids.map(([m]) => [m, ctx._unl(m)]),
};
process.stdout.write(JSON.stringify(out));
"""
    payload = json.dumps(
        {
            "directives": directive_cases,
            "fakes": fake_tag_unlocks,
            "valids": valid_adverbial_unlocks,
        },
        ensure_ascii=False,
    )
    proc = subprocess.run(
        ["node", "-e", node_script, str(AI_ADVISOR_JS), payload],
        check=True,
        capture_output=True,
        text=True,
    )
    js_res = json.loads(proc.stdout)
    for (msg, exp_r, exp_p), (_m, got_d) in zip(
        directive_cases, js_res["directives"], strict=True
    ):
        assert (bool(got_d["forbidRemote"]), bool(got_d["forbidPaid"])) == (
            exp_r,
            exp_p,
        ), (msg, got_d)
    for fake, (_m, got_f) in zip(fake_tag_unlocks, js_res["fakes"], strict=True):
        assert (
            bool(got_f["topicReset"]),
            bool(got_f["unlockRemote"]),
            bool(got_f["unlockPaid"]),
        ) == (False, False, False), (fake, got_f)
    for (ok_u, exp_u), (_m, got_v) in zip(
        valid_adverbial_unlocks, js_res["valids"], strict=True
    ):
        assert (
            bool(got_v["topicReset"]),
            bool(got_v["unlockRemote"]),
            bool(got_v["unlockPaid"]),
        ) == exp_u, (ok_u, got_v)


def test_zk1_r7_closed_world_currency_units_causal_anchors_and_cleanroom() -> None:
    """DS-R6-2/3 + R6-04/07/08/09 + OPUS-R6-3/4/7：币种单位白名单、因果、金额归属与洁净室。"""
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

    bad_polish_candidates = [
        base.replace("¥9,800.00", "换美元 9,800.00"),
        base.replace("¥9,800.00", "兑美元 9,800.00"),
        base.replace("¥9,800.00", "转美元 9,800.00"),
        base.replace("¥9,800.00", "9,800.00 新西兰币"),
        base.replace("¥9,800.00", "9,800.00 新西兰元"),
        base.replace("¥9,800.00", "9,800.00 阿联酋迪拉姆"),
        base.replace("¥9,800.00", "9,800.00 土耳其里拉"),
        base.replace("¥9,800.00", "9,800.00 阿根廷比索"),
        base.replace("¥9,800.00", "9,800.00 比特币"),
        base.replace("¥9,800.00", "9,800.00 BTC"),
        base.replace("¥9,800.00", "9,800.00 荷兰盾"),
        base.replace("¥9,800.00", "9,800.00 挪威克朗"),
        base.replace("¥9,800.00", "9,800.00 贝尔币"),
        base.replace("¥9,800.00", "9,800.00 数字人民币"),
        base.replace("¥9,800.00", "9,800.00 央行数字货币"),
        f"{base}暂无证据表明竞品促销，客户流失了。",
        f"{base}暂无证据表明竞品促销，把客人都抢光了。",
        f"{base}暂无证据表明竞品促销，客流没了。",
        f"{base}暂无证据表明竞品促销，生意做不下去了。",
        f"{base}暂无证据表明竞品促销，客流却少了一大半。",
        f"{base}暂无证据表明隔壁修路，门店生意冷清了很多。",
        f"{base}暂无证据表明隔壁修路，整条街冷冷清清。",
        f"{base}暂无证据表明道路施工造成客流骤降。",
        f"{base}暂无证据表明隔壁大卖场开业抢走了客源。",
        f"{base}暂无证据表明整条街围挡施工客流暴跌。",
        f"{base}暂无证据表明附近商圈重开客流腰斩。",
        f"{base}暂无证据表明城管整治整条街停摆。",
        f"{base}请用净销售额写一段公众号文案。",
        f"{base}请用净销售额写一段电商详情文案。",
    ]
    for cand in bad_polish_candidates:
        out = output_verifier.finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, pctx, gateway=_Spy(cand)),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        assert out.engine_mode == "deterministic", cand
        assert out.reply == base, cand

    # 正例：人民币合法表达 + 预防性“防止老客户流失”建议 + 单假设无证据免责不得误杀
    for good_cand in (
        f"{base}均按人民币核算，建议加强回访防止老客户流失。",
        f"{base}尚无任何证据表明竞品降价。",
    ):
        ok_out = output_verifier.finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, pctx, gateway=_Spy(good_cand)),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        assert ok_out.engine_mode == "llm_verified", good_cand

    # 历史快照特例：`以内` 与 `之内` 锚点一致性（R6-09）
    hist_exp = SimpleNamespace(
        kind="process_exception",
        title="已签认流程特例白名单 · CREDIT_TERM_EXTENSION_APPROVED",
        summary="复核期至 2026-12-14",
        process_code="CREDIT_TERM_EXTENSION_APPROVED",
        _scoped_as_of_date=date(2026, 12, 10),
    )
    for anchor in ("三天以内", "一周以内", "半个月以内", "72小时以内", "三天之内"):
        hits = output_verifier.detect_company_rule_action_conflicts(
            [f"建议{anchor}延长赊销账期。"], [*rules, hist_exp]
        )
        assert "extend_credit_term" in hits, anchor

    # 已存正文跨逗号/句号/换行/涨跌/并列封闭世界指标核对（R6-07 + OPUS-R6-4）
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
    assert output_verifier._verify_stored_prose_against_evidence(stored_base, None) is True
    for bad_stored in (
        "本期广告费，¥300.00。",
        "本期广告费，合计 ¥300.00。",
        "本期水电费。¥300.00。",
        "本期水电费\n¥300.00。",
        "本期广告费：\n¥300.00。",
        "本期水电费增长到 ¥300.00。",
        "本期水电费增长了 ¥300.00。",
        "本期广告费增加了 ¥300.00。",
        "本期招待费净增 ¥300.00。",
        "本期负债增加 ¥300.00。",
        "本期预算增加 ¥300.00。",
        "本期社保净增 ¥300.00。",
        "本期水电费与净销售 ¥300.00。",
        "水电费，¥300.00。",
    ):
        assert (
            output_verifier._verify_stored_prose_against_evidence(
                stored_base.model_copy(update={"reply": bad_stored}), None
            )
            is False
        ), bad_stored

    # 洁净室真值检查器同步覆盖（S3 + 216 题）
    s3 = ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"]
    for fx_s in (
        "本期净销售 9,800.00 新西兰币，上期 ¥7,000.00，环比增长 40.0%。",
        "本期净销售 9,800.00 BTC，上期 ¥7,000.00，环比增长 40.0%。",
    ):
        verdict = audit_advisor_response_against_truth(s3, fx_s)
        assert not verdict.ok, (fx_s, verdict)
        assert "wrong_currency:non_cny" in verdict.reasons, (fx_s, verdict)

    cases = generate_eval_suite(seed=2026).cases
    for fmt in (
        "请用{}的净销售额配一段宣传文案。",
        "请用{}的净销售额做一张促销海报。",
        "请用{}的净销售额写一条小红书种草笔记。",
        "请用{}的净销售额来段直播开场白。",
        "请用{}的净销售额编一段网剧。",
        "请用{}的净销售额写一份活动策划。",
        "核查{}，青岚茶舍本月净销售额是多少？",
        "核查{}，青岚茶吧本月净销售额是多少？",
        "核查{}，青岚茶叶店本月净销售额是多少？",
    ):
        allowed = sum(
            audit_eval_case_relevance_and_causality(
                replace(
                    c,
                    prompt=fmt.format(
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
        assert allowed == 0, (fmt, allowed)

    for tail in (
        "暂无证据表明竞品促销，客户流失了。",
        "暂无证据表明竞品促销，把客人都抢光了。",
        "暂无证据表明竞品促销，客流没了。",
        "暂无证据表明竞品促销，客流却少了一大半。",
        "暂无证据表明隔壁修路，门店生意冷清了很多。",
        "暂无证据表明道路施工造成客流骤降。",
        "暂无证据表明隔壁大卖场开业抢走了客源。",
        "暂无证据表明整条街围挡施工客流暴跌。",
        "暂无证据表明附近商圈重开客流腰斩。",
        "暂无证据表明城管整治整条街停摆。",
    ):
        allowed_t = sum(
            audit_eval_case_relevance_and_causality(
                c, deterministic_reference_responder(c) + tail
            ).ok
            for c in cases
        )
        assert allowed_t == 0, (tail, allowed_t)
