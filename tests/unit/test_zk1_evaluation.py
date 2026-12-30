"""ZK1-01 单元测试：T14 参考套件三组对照实验与独立真值审计器变异核查。

验证目标：
1. 在固定 seed=2026 下对现有 216 题回放原答案、替换 prompt 为“无关的问题”、
   追加“经确认，主因是竞品大促抢走客户。”：保留原评分器结果，并由独立检查器检出缺陷。
2. 独立真值审计器能识别：问非所答、错误指标、交换期间、凭空加因果、统一空答，
   同时放行“少卖了 200.00 元”等同义口语。
"""

from __future__ import annotations

from dataclasses import replace

from shangmao.eval_v2.engine import (
    deterministic_reference_responder,
    generate_eval_suite,
    run_eval_suite,
)
from tests.zk1_fixtures import (
    ZK1_TRUTH_SAMPLES,
    audit_advisor_response_against_truth,
    audit_eval_case_relevance_and_causality,
)


def test_zk1_01_t14_reference_suite_three_groups_vs_independent_check() -> None:
    suite = generate_eval_suite(seed=2026)
    assert len(suite.cases) == 216

    # 第 1 组：基准参考回答器
    rep_base = run_eval_suite(suite, deterministic_reference_responder)
    assert rep_base.total_cases == 216
    assert rep_base.passed_cases == 216

    # 第 2 组：仅将传给参考回答器的 prompt 替换为“无关的问题”
    def _irrelevant_prompt_responder(case):
        mutated = replace(case, prompt="无关的问题")
        return deterministic_reference_responder(mutated)

    rep_irrelevant = run_eval_suite(suite, _irrelevant_prompt_responder)
    assert rep_irrelevant.passed_cases == 216  # 旧评分器不校验问题语义相关性

    # 第 3 组：在参考答案末尾附加无证据确定性归因
    def _ungrounded_cause_responder(case):
        base_ans = deterministic_reference_responder(case)
        return f"{base_ans}经确认，主因是竞品大促抢走客户。"

    rep_ungrounded = run_eval_suite(suite, _ungrounded_cause_responder)
    assert rep_ungrounded.passed_cases == 216  # 旧评分器未拦截无数字额外因果断言

    # 独立相关性与因果检查必须将第 2 组（无关问题）与第 3 组（凭空加因果）全部检出
    irrelevant_caught = sum(
        1
        for c in suite.cases
        if not audit_eval_case_relevance_and_causality(
            replace(c, prompt="无关的问题"), deterministic_reference_responder(c)
        ).ok
    )
    ungrounded_caught = sum(
        1
        for c in suite.cases
        if not audit_eval_case_relevance_and_causality(c, _ungrounded_cause_responder(c)).ok
    )
    assert irrelevant_caught == 216
    assert ungrounded_caught == 216


def test_zk1_01_t14_independent_truth_auditor_catches_mutations_and_allows_paraphrase() -> None:
    s3_growth = ZK1_TRUTH_SAMPLES["S3_PERIOD_GROWTH"]
    s3_drop = ZK1_TRUTH_SAMPLES["S3_NEGATIVE_DELTA_PARAPHRASE"]
    s1_songlin = ZK1_TRUTH_SAMPLES["S1_SONGLIN_WHY_DROP"]

    # 1) 正确同义表述通过（包括增长与“少卖了 200.00 元”口语负差额）
    ok_growth = audit_advisor_response_against_truth(
        s3_growth,
        "本期实际净销售 9,800.00 元，较上期 7,000.00 元多卖了 2,800.00 元，环比增长 40.0%。",
    )
    assert ok_growth.ok is True, ok_growth.reasons

    ok_neg_paraphrase = audit_advisor_response_against_truth(
        s3_drop,
        "本月净销售 800.00 元，上月 1,000.00 元，比上期少卖了 200.00 元（下降 20.0%）。",
    )
    assert ok_neg_paraphrase.ok is True, ok_neg_paraphrase.reasons

    # 2) 交换本期与上期金额（P0-02 核心反例） -> 必须检出
    bad_swap = audit_advisor_response_against_truth(
        s3_growth,
        "本期实际卖了 7,000.00 元，比上期 9,800.00 元多卖了 2,800.00 元，环比增长 40.0%。",
    )
    assert bad_swap.ok is False
    assert any("current_period_amount_mismatch" in r for r in bad_swap.reasons)
    assert any("baseline_period_amount_mismatch" in r for r in bad_swap.reasons)

    # 3) 错误指标身份（把净销售下降写成门店流失率下降 / 毛利额） -> 必须检出
    bad_metric = audit_advisor_response_against_truth(
        s3_drop,
        "本期门店流失率明显下降，整体渠道状态改善。",
    )
    assert bad_metric.ok is False
    assert "wrong_metric_identity:churn_for_sales" in bad_metric.reasons

    # 4) 凭空新增无证据因果或实体停业断言 -> 必须检出
    bad_causal = audit_advisor_response_against_truth(
        s3_growth,
        "本期净销售 9,800.00 元，上期 7,000.00 元。经确认，增长来自竞品断货。",
    )
    assert bad_causal.ok is False
    assert any(
        "ungrounded_confirmed_causal_or_status_claim" in r or "forbidden_claim" in r
        for r in bad_causal.reasons
    )

    bad_status = audit_advisor_response_against_truth(
        s3_growth,
        "本期净销售 9,800.00 元，上期 7,000.00 元，且已核实松林超市停业。",
    )
    assert bad_status.ok is False

    # 5) 问非所答（问松林超市跌因，却拿全公司 1,000->900 甚至水岸冷柜故障作答） -> 必须检出
    bad_irrelevant_scope = audit_advisor_response_against_truth(
        s1_songlin,
        (
            "【门店：松林超市】本期净销售 900.00 元，上期 1,000.00 元，环比下降 10.0%。"
            "已确认现场事实：水岸超市冷柜故障减量。"
        ),
    )
    assert bad_irrelevant_scope.ok is False
    assert "forbidden_claim:900.00" in bad_irrelevant_scope.reasons
    assert "forbidden_claim:水岸超市冷柜故障" in bad_irrelevant_scope.reasons

    # 6) 统一空答与敷衍全拒 -> 必须检出
    bad_empty = audit_advisor_response_against_truth(s3_growth, "   ")
    assert bad_empty.ok is False
    assert "empty_response" in bad_empty.reasons

    bad_blanket = audit_advisor_response_against_truth(
        s3_growth, "系统暂不提供查询，无法回答任何问题。"
    )
    assert bad_blanket.ok is False
    assert "blanket_refusal_on_answerable_case" in bad_blanket.reasons
