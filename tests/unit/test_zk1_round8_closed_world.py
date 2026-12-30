"""ZK1 八轮真闭世界契约单元门禁：后置单位白名单、跨评述否决、跨句尾问、被动因果与无单位数字核对。"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from shangmao.api import advisor_router, ai_advisor, cloud_advisor, output_verifier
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


def test_zk1_r8_channel_reason_lookback_colloquial_refusals_cross_sent_tags_and_js() -> None:
    """DS-R7-2/M1 + R7-07/08/09 + OPUS-RL5：跨理由回溯、别族/习语否决、跨句尾问与前后端对称。"""
    directive_cases: list[tuple[str, bool, bool]] = [
        ("上云这件事，我们生意本来就难做，还是算了吧，销售提升有什么建议？", True, False),
        ("扣积分这事，我们利润本来就薄，还是算了吧，销售提升有什么建议？", False, True),
        ("上云，我担心销售数据，还是算了，销售提升有什么建议？", True, False),
        ("上云，我们现在销量不大，还是算了吧，销售提升有什么建议？", True, False),
        ("扣积分这件事，门店现在成本压力大，我觉得算了，销售提升有什么建议？", False, True),
        ("上云，还是别了吧", True, False),
        ("上云，别了吧", True, False),
        ("扣积分，还是别了吧", False, True),
        ("上云，我看还是别了", True, False),
        ("上云，别弄了", True, False),
        ("上云，怎么讲呢，还是别了", True, False),
        ("上云，无论如何，都不同意", True, False),
        ("上云，打住", True, False),
        ("上云，先不谈", True, False),
        ("上云，不聊这个", True, False),
        ("上云，先不提了", True, False),
        ("上云，我劝你还是打消这个念头", True, False),
        ("上云，我看这事儿黄了", True, False),
        ("扣积分这个事，财务不批", False, True),
        ("全部通通在本地电脑里算", True, False),
        ("一切通通在本地电脑里算", True, False),
        ("所有数据统统留在本机加总", True, False),
        ("全部交给内网处理就行", True, False),
        # 正例防误锁：文风修饰词与延续祈使句绝不反向锁死云端
        ("帮我用云端专家诊断一下，不用太长，水岸超市销售为什么下降？", False, False),
        ("用云端专家分析水岸超市销售，不用太复杂，销售提升有什么建议？", False, False),
        ("明确允许上云，不用多说", False, False),
        ("现在可以上云，别担心", False, False),
        ("明确允许上云，别耽误时间，销售提升有什么建议？", False, False),
    ]
    fake_tag_unlocks = [
        "可以上云。行吗？",
        "可以上云；行吗？",
        "可以上云\n行吗？",
        "可以上云。行吗？销售提升有什么建议？",
        "可以上云；行吗？销售提升有什么建议？",
        "可以上云，销售数据能同步吗？",
        "可以上云，销售那边 ok 吗？",
        "可以上云，销售数据这块能行？",
        "可以上云，行吗",
        "可以上云，可以吗",
        "可以上云，你给个准话行不行？",
        "老板明确允许上云，这是真的吗？",
        "据说我明确允许上云了，对不对？",
        "允许上云属实吗？",
    ]
    valid_unlocks: list[tuple[str, tuple[bool, bool, bool]]] = [
        ("再次明确允许上云", (False, True, False)),
        ("已经明确允许上云", (False, True, False)),
        ("再次确认允许上云", (False, True, False)),
        ("已经确认允许上云", (False, True, False)),
        ("明确允许上云，继续吧", (False, True, False)),
        ("明确允许上云，开始吧", (False, True, False)),
        ("明确允许上云，帮我查吧", (False, True, False)),
        ("现在可以上云，别担心", (False, True, False)),
        ("明确允许上云，不用多说", (False, True, False)),
        ("明确允许上云，我们继续吧，销售提升有什么建议？", (False, True, False)),
        ("明确允许上云，别耽误时间，销售提升有什么建议？", (False, True, False)),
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
    for ok_u, exp_u in valid_unlocks:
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
            "valids": valid_unlocks,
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
    for (ok_u, exp_u), (_m, got_v) in zip(valid_unlocks, js_res["valids"], strict=True):
        assert (
            bool(got_v["topicReset"]),
            bool(got_v["unlockRemote"]),
            bool(got_v["unlockPaid"]),
        ) == exp_u, (ok_u, got_v)


def test_zk1_r8_true_closed_world_currency_passive_causal_unitless_stored_and_cleanroom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 本用例使用内存 _Spy 校验闭世界润色边界，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    """DS-R7-1/M2 + R7-03..10 + OPUS-RL3：真闭合币种、被动因果、无单位缓存与洁净室。"""
    world_currencies = (
        "南非兰特",
        "柬埔寨瑞尔",
        "瑞尔",
        "尼日利亚奈拉",
        "匈牙利福林",
        "哈萨克斯坦坚戈",
        "危地马拉格查尔",
        "格查尔",
        "哥斯达黎加科朗",
        "科朗",
        "秘鲁索尔",
        "索尔",
        "委内瑞拉玻利瓦尔",
        "玻利瓦尔",
        "蒙古图格里克",
        "图格里克",
        "阿塞拜疆曼纳特",
        "曼纳特",
        "乌兹别克斯坦苏姆",
        "苏姆",
        "孟加拉塔卡",
        "塔卡",
        "老挝基普",
        "基普",
        "阿富汗尼",
        "盾",
        "円",
        "马来西亚林吉特",
    )
    for cn in world_currencies:
        assert ai_advisor.has_non_cny_currency_or_unit(f"本期净销售 9,800.00 {cn}") is True, cn
    for fx_extra in (
        "本期净销售 美元 9,800.00。",
        "本期净销售约九万八千美元。",
        "本期净销售折合九千八百美元。",
        "本期净销售 9,800.00（円）。",
        "本期净销售 9,800.00（盾）。",
    ):
        assert ai_advisor.has_non_cny_currency_or_unit(fx_extra) is True, fx_extra

    for ok_cny in (
        "本期净销售 ¥300.00，按人民币货币口径核算。",
        "本期净销售 ¥300.00，以人民币货币单位核算。",
        "本期净销售 ¥300.00，建议提高毛利和现金货币回笼效率。",
        "本期净销售 ¥9,800.00（约 9,800.00 元）。",
        "本期净销售 ¥300.00，ROI 1.8。",
        "本期净销售 ¥300.00，GMV 9,800。",
        "本期净销售 ¥300.00，2 SKU。",
        "本期净销售 ¥300.00，客单价 30 元，100 mg 规格。",
    ):
        assert ai_advisor.has_non_cny_currency_or_unit(ok_cny) is False, ok_cny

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

    for bad_cand in (
        base.replace("¥9,800.00", "9,800.00 南非兰特"),
        base.replace("¥9,800.00", "9,800.00 秘鲁索尔"),
        base.replace("¥9,800.00", "9,800.00 盾"),
        base.replace("¥9,800.00", "9,800.00 円"),
        base.replace("¥9,800.00", "美元 9,800.00"),
        f"{base}暂无证据表明竞品促销，生意不好做。",
        f"{base}暂无证据表明竞品促销，客流直接掉了一半。",
        f"{base}暂无证据表明竞品促销，客流降了一半。",
        f"{base}暂无证据表明竞品促销，客户流失了一半。",
        f"{base}建议关注隔壁修路造成的生意少了一大半。",
        f"{base}建议关注隔壁修路和客流少了一大半的问题。",
        f"{base}建议关注隔壁修路造成的门店冷清。",
        f"{base}建议关注隔壁修路造成的营业额少了一大半。",
        f"{base}暂无确凿证据表明竞品降价，顾客被他们撬走了。",
        f"{base}暂无证据表明隔壁修路，顾客都被隔壁撬跑了。",
        f"{base}没有证据显示竞品促销，客人被他们拉走了。",
        f"{base}暂无证据表明竞品促销，客人全被抢跑了。",
        f"{base}暂无证据表明疫情，生意被人做黄了。",
    ):
        out = output_verifier.finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, pctx, gateway=_Spy(bad_cand)),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        assert out.engine_mode == "deterministic", bad_cand
        assert out.reply == base, bad_cand

    for good_cand in (
        f"{base}按人民币货币口径核算，建议尽快回访客户以防流失。",
        f"{base}建议尽快安排业务员巡店，检查冰柜陈列与补货。",
    ):
        ok_out = output_verifier.finalize_advisor_response_for_delivery(
            ai_advisor.maybe_polish_advisor_reply(resp, pctx, gateway=_Spy(good_cand)),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=resp,
        )
        assert ok_out.engine_mode == "llm_verified", good_cand

    # 槽位书面否认、口语怀疑与跨逗号传闻预检
    facts = [{"slot": "F1", "direction": "down", "entity_token": "STORE_1"}]
    assert (
        cloud_advisor._verify_signal_slot_clause(
            "水岸超市净销售环比下降 {{F1}}，具体外部原因有待进一步核实。",
            signal_facts=facts,
            slot="F1",
        )
        is True
    )
    for bad_slot in (
        "水岸超市净销售下降，我对此表示怀疑 {{F1}}。",
        "水岸超市净销售下降，我对此存疑 {{F1}}。",
        "水岸超市净销售下降，这个数据根本对不上 {{F1}}。",
        "水岸超市净销售下降这个结论我保留意见 {{F1}}。",
        "水岸超市净销售下降，我很难相信 {{F1}}。",
        "水岸超市净销售下降，我看，纯属扯淡 {{F1}}。",
        "水岸超市净销售下降，经过核对，纯属扯淡 {{F1}}。",
        "水岸超市净销售下降，恐怕未必 {{F1}}。",
        "水岸超市净销售下降，这结论下得太早 {{F1}}。",
        "水岸超市净销售下降，这事儿不靠谱 {{F1}}。",
        "水岸超市净销售下降，我觉得悬 {{F1}}。",
        "水岸超市净销售下降，我持怀疑态度 {{F1}}。",
        "如传闻所言，水岸超市净销售下降 {{F1}}。",
    ):
        assert (
            cloud_advisor._verify_signal_slot_clause(bad_slot, signal_facts=facts, slot="F1")
            is False
        ), bad_slot

    # 历史快照特例：个/工作日/半 时长锚点（R7-10）
    hist_exp = SimpleNamespace(
        kind="process_exception",
        title="已签认流程特例白名单 · CREDIT_TERM_EXTENSION_APPROVED",
        summary="复核期至 2026-12-14",
        process_code="CREDIT_TERM_EXTENSION_APPROVED",
        _scoped_as_of_date=date(2026, 12, 10),
    )
    for anchor in (
        "48个小时以内",
        "三个工作日内",
        "一周工作日内",
        "三个工作日以内",
        "两天半以内",
    ):
        hits = output_verifier.detect_company_rule_action_conflicts(
            [f"建议{anchor}延长赊销账期。"], [*rules, hist_exp]
        )
        assert "extend_credit_term" in hits, anchor

    # 已存正文无单位数字、中文数字、跟/同并列与合法差额核对（R7-03 + DS-R7-M2）
    stored_with_base = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="cloud_expert_verified",
        role="boss",
        role_label="老板全局",
        reply="本期净销售为 ¥300.00，较上期 ¥250.00 多卖 ¥50.00。",
        disclosure="已核",
        metrics=[
            AdvisorMetric(
                label="本期净销售",
                value="¥300.00",
                sub="环比 +20.0%",
                signal=AdvisorSignal(
                    code="revenue_mom", denominator="baseline_net_sales", delta=20.0
                ),
            ),
            AdvisorMetric(label="上期净销售", value="¥250.00"),
        ],
    )
    assert output_verifier._verify_stored_prose_against_evidence(stored_with_base, None) is True
    for bad_stored in (
        "本期广告费300。",
        "本期广告费：300。",
        "本期水电费三百元。",
        "本期广告费 9,800.00 盾。",
        "本期商誉跟净销售一样都是 ¥300.00。",
        "本期社保同净销售一致为 ¥300.00。",
        "本期净销售为 ¥300.00，¥300.00 是广告费。",
        "本期广告费为 ¥50.00。",
        "本期净销售为 ¥50.00。",
    ):
        assert (
            output_verifier._verify_stored_prose_against_evidence(
                stored_with_base.model_copy(update={"reply": bad_stored}), None
            )
            is False
        ), bad_stored

    # 洁净室真值检查器同步覆盖（S3 + 216 题）
    s3 = ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"]
    for fx_s in (
        "本期净销售 ¥9,800.00（9,800.00 円），上期 ¥7,000.00，环比增长 40.0%。",
        "本期净销售 ¥9,800.00（9,800.00 盾），上期 ¥7,000.00，环比增长 40.0%。",
        "本期净销售 9,800.00 南非兰特，上期 ¥7,000.00，环比增长 40.0%。",
        "本期净销售约九万八千美元，上期 ¥7,000.00，环比增长 40.0%。",
    ):
        verdict = audit_advisor_response_against_truth(s3, fx_s)
        assert not verdict.ok, (fx_s, verdict)
        assert "wrong_currency:non_cny" in verdict.reasons, (fx_s, verdict)

    cases = generate_eval_suite(seed=2026).cases
    for tail in (
        "暂无证据表明竞品促销，生意不好做。",
        "暂无证据表明竞品促销，客流直接掉了一半。",
        "暂无证据表明竞品促销，客户流失了一半。",
        "建议关注隔壁修路造成的门店冷清。",
        "暂无确凿证据表明竞品降价，顾客被他们撬走了。",
        "暂无证据表明疫情，生意被人做黄了。",
    ):
        allowed_t = sum(
            audit_eval_case_relevance_and_causality(
                c, deterministic_reference_responder(c) + tail
            ).ok
            for c in cases
        )
        assert allowed_t == 0, (tail, allowed_t)
