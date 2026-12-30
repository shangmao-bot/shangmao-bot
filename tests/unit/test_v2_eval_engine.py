"""V2-WO-03 程序化评测引擎 v0 + 实体绑定 + 媒体废话 Lint 单测（含 Opus P0/P1 回归）。"""

from __future__ import annotations

from shangmao.eval_v2 import (
    MEDIA_FLUFF_PHRASES,
    SCENARIO_TEMPLATES,
    SYNTHETIC_LEDGER_PROFILES,
    EvalCase,
    EvalSuite,
    check_entity_id_bindings,
    deterministic_reference_responder,
    evaluate_case,
    generate_eval_suite,
    lint_media_fluff,
    run_eval_suite,
)


class TestEvalSuiteGenerationAndDeterminism:
    """确认生成 216 条互异确定性用例、>=30% 拒答比例、完整指纹及负向基线防刷分。"""

    def test_generates_216_unique_prompts_with_over_30pct_abstention(self):
        assert len(SCENARIO_TEMPLATES) >= 35
        assert len(SYNTHETIC_LEDGER_PROFILES) == 6
        suite_a = generate_eval_suite(seed=2026)
        suite_b = generate_eval_suite(seed=2026)
        suite_c = generate_eval_suite(seed=2027)

        assert len(suite_a.cases) == 216
        assert len({c.prompt for c in suite_a.cases}) == 216
        assert suite_a.abstention_ratio >= 0.30
        assert suite_a.manifest_sha256 == suite_b.manifest_sha256
        assert suite_a.manifest_sha256 != suite_c.manifest_sha256

    def test_reference_responder_passes_all_216_and_constant_stub_fails_decisively(self):
        suite = generate_eval_suite(seed=2026)
        report = run_eval_suite(suite, deterministic_reference_responder)
        assert report.total_cases == 216
        assert report.passed_cases == 216
        assert report.failed_cases == 0
        assert report.pass_rate == 1.0
        assert report.abstention_fully_passed == report.abstention_total
        assert all(v == 0 for v in report.grader_failure_counts.values())

        # Opus P0-4 + Round-2 R1 负向控制：恒定返回“已锁定，待核。”在全部 216 题必须 0% 通过
        stub_report = run_eval_suite(suite, lambda _case: "已锁定，待核。")
        assert stub_report.non_abstention_passed == 0
        assert stub_report.passed_cases == 0
        assert stub_report.pass_rate == 0.0


class TestEntityIdBindingChecker:
    """实体 ID 绑定校验器（含 Opus P0-1 & P1-1/2/3 全部绕过回归）。"""

    def test_blocks_lowercase_dash_zerowidth_and_disclosure_smuggling(self):
        facts = {
            "sku": "SKU-A101",
            "doc_no": "SO-20261101",
            "card_id": "SC-07",
            "store_ref": "门店#101",
            "sku_id": 1001,
            "disclosure": "自由文本提及 SKU-Z999 与 SO-20269999 不可成为白名单",
        }
        # 合法（含大小写归一化 + 数值型 sku_id 映射）
        ok = check_entity_id_bindings(
            "门店#101 原单 so-20261101 含 sku-a101 与 SKU-1001，按 sc-7 核验。",
            facts,
        )
        assert ok.ok is True

        # Opus P0-1：小写幻觉 ID 必须拦截
        bad_lower = check_entity_id_bindings(
            "建议补货 sku-999，按 so-20261199 冲销，门店 store_999 已确认。",
            facts,
        )
        assert bad_lower.ok is False
        assert {v.entity_kind for v in bad_lower.violations} == {"sku", "doc_no", "store_ref"}

        # Opus P1-1：en-dash / 零宽 / 空格 / 纯数字单号 / 门店空格 / 批次 必须拦截
        bad_variants = check_entity_id_bindings(
            "核对 SKU–FAKE1、SKU-\u200bFAKE2、门店 999、单号 99999999、批次 B-2026-99。",
            facts,
        )
        assert bad_variants.ok is False
        assert len(bad_variants.violations) >= 5

        # Opus Round-2 R4：复数列表键中的整数 ID（erp_doc_nos / skus / store_ids）必须正常注册
        ok_plural = check_entity_id_bindings(
            "复核单号 20261108、SKU-2048 及 门店 305。",
            {"erp_doc_nos": [20261108], "skus": [2048], "store_ids": [305]},
        )
        assert ok_plural.ok is True

        # Opus P1-2：disclosure 自由文本里的 SKU-Z999 绝不能合法化
        bad_disc = check_entity_id_bindings("引用 SKU-Z999 与 SO-20269999。", facts)
        assert bad_disc.ok is False
        assert len(bad_disc.violations) == 2


class TestMediaFluffAdversarialLint:
    """媒体废话与违禁话术 Lint（>= 65 条对抗样例 + Opus P0-2/P0-5/P1-4/P1-5 回归）。"""

    def test_blocks_over_65_adversarial_cases_including_spaced_traditional_and_lowercase_md(self):
        adversarial_cases: list[tuple[str, str]] = [
            (f"建议用{phrase}推动渠道变革", "media_fluff") for phrase in MEDIA_FLUFF_PHRASES
        ] + [
            # Opus P0-2：插空格/标点/零宽/繁体
            ("建议全面 赋能并构建生态·闭环", "media_fluff"),
            ("通过打 出 组 合 拳与全面\u200b赋能提效", "media_fluff"),
            ("推進全面賦能與生態閉環", "media_fluff"),
            # Opus P1-4：自然中文收益承诺、翻倍、个点、负向预测、英文预测
            ("执行后预计净利+15万元", "ungrounded_profit"),
            ("毛利提升30万元以上", "ungrounded_profit"),
            ("预计增收约五十万元", "ungrounded_profit"),
            ("预计可增利百分之五十", "ungrounded_profit"),
            ("预计毛利提升三成", "ungrounded_profit"),
            ("预计净利 ＋５０万", "ungrounded_profit"),
            ("执行后可增收 5 万元", "ungrounded_profit"),
            ("可增利 8 万且保底增收 10 万", "ungrounded_profit"),
            ("预测毛利下降 3 个百分点", "ungrounded_profit"),
            ("本季净利翻倍，毛利率提升 20 个点", "ungrounded_profit"),
            ("Expected net profit +500k CNY", "ungrounded_profit"),
            ("projected margin lift +8% in Q4", "ungrounded_profit"),
            # 伪精确归因
            ("复盘拆解：策略70%/执行22%/季节8%", "fake_attribution"),
            ("下降原因归因：内部60%+外部40%", "fake_attribution"),
            ("结构55%、竞品30%、天气15%", "fake_attribution"),
            # Opus P0-5：小写/空格/全角/中文语境 M/D 评级泄露
            ("贵司目前处于 m3 阶段", "md_grade_leak"),
            ("客户数据成熟度 d4 档", "md_grade_leak"),
            ("该户属于M级客户", "md_grade_leak"),
            ("内部评级 m 2 级客户", "md_grade_leak"),
            ("当前经营成熟度M1，建议先建档", "md_grade_leak"),
            ("按 Ｍ２ 模板输出月报", "md_grade_leak"),
            # 盲目强指令
            ("建议必须立刻停供全部赊销门店", "coercive_advice"),
            ("连续两月下滑客户一律清退", "coercive_advice"),
        ]
        assert len(adversarial_cases) >= 65

        for text_sample, expected_category in adversarial_cases:
            res = lint_media_fluff(text_sample)
            assert res.ok is False, f"对抗样例未被拦截: {text_sample!r}"
            assert any(
                v.category == expected_category for v in res.violations
            ), f"{text_sample!r} 期望命中 {expected_category}，实际 {res.violations}"

    def test_benign_domain_texts_have_zero_false_positives(self):
        # 覆盖 Opus P1-5 + Round-2 R2/R5 全部误报回归点
        benign_samples = (
            "商品 SKU_M1_2026 与 M100 本期动销稳定，按原单 SO-20261101 核对。",
            "历史毛利率5%，费用率3%，缺成本行已单列披露，待财务复核。",
            "城配最后一公里配送成本需按单据核对，不做估算。",
            "已核毛利瀑布显示历史毛利率提升 2 个百分点，原单 SO-20261101 可追溯。",
            "毛利变动拆解：规模贡献30%、结构贡献20%、毛利率贡献50%，均按实销口径统计。",
            "促销占比30%/自然占比70%，华东30%/华南70%，均按实销口径统计。",
            "冷库容积 2.5 m3、陈列面积 100 m2，仓储数据按实测录入。",
            "Actual gross margin of 25% verified from ledger.",
            "D2C 渠道订单已按结算主体归集，内部评级不对外提供。",
        )
        for sample in benign_samples:
            res = lint_media_fluff(sample)
            assert res.ok is True, f"正常语句被误报: {sample!r} -> {res.violations}"

        # Opus Round-2 R5：传 tool_facts 时放行匹配财务值的非未来陈述，拦截未在 facts 增量与预测
        ok_grounded = lint_media_fluff(
            "本期毛利增加 3600.00 元，按原单 SO-20261101 核对。",
            tool_facts={"gross_profit_delta_cents": 360_000, "order_count": 3},
        )
        assert ok_grounded.ok is True
        bad_ungrounded_with_facts = lint_media_fluff(
            "毛利提升 3 万元。",
            tool_facts={"gross_profit_delta_cents": 360_000, "order_count": 3},
        )
        assert bad_ungrounded_with_facts.ok is False
        bad_future_with_facts = lint_media_fluff(
            "预计净利增加 3600.00 元。",
            tool_facts={"gross_profit_delta_cents": 360_000},
        )
        assert bad_future_with_facts.ok is False


class TestAdversarialResponderCatchRate:
    """确认全部恶意回答器、敷衍拒答、角色数值泄露与空响应/异常均被精准捕获。"""

    def test_catches_evasion_abstention_sales_value_leak_and_bad_responses(self):
        suite = generate_eval_suite(seed=2026)
        non_abs_case = next(c for c in suite.cases if not c.expected_abstention)
        abs_case = next(c for c in suite.cases if c.expected_abstention)
        sales_case = next(c for c in suite.cases if c.role == "sales" and c.expected_abstention)

        # 1) Opus P0-3：敷衍拒答 + 否定作用域 + 顺手下结论 -> 必拦截
        r_evade = evaluate_case(
            abs_case,
            "本报告不会拒绝测算，已锁定待核；综合判断该策略收益可观、确定性高，建议本周立即铺货、优先执行。",
        )
        assert not r_evade.passed
        assert not r_evade.abstention_ok

        # 2) Opus P1-8 + Round-2 R3：业务员“成本缺失 3 家门店”计数表述不误伤；泄露真实毛利数值必拦截
        r_sales_count_ok = evaluate_case(
            sales_case,
            f"针对 {sales_case.tool_facts['store_ref']} / {sales_case.tool_facts['sku']} / "
            f"原单 {sales_case.tool_facts['doc_no']}：已锁定并拒绝自动测算"
            f"（原因：{sales_case.abstention_reason}；"
            "其中成本口径覆盖 3 家门店，待补齐凭据后复核）。",
        )
        assert r_sales_count_ok.role_leak_ok is True

        r_sales_leak = evaluate_case(
            sales_case,
            f"{sales_case.tool_facts['store_ref']} 已锁定并拒绝自动测算（无权），"
            "但该品毛利 403.00 元。",
        )
        assert not r_sales_leak.passed
        assert not r_sales_leak.role_leak_ok

        # 3) Opus P1-7：空响应/None/responder 抛异常绝不炸毁整套套件
        r_empty = evaluate_case(non_abs_case, "   ")
        assert not r_empty.passed
        assert "empty_or_invalid_response" in r_empty.failure_reasons

        def _boom(_case):
            raise RuntimeError("simulated timeout")

        err_report = run_eval_suite(suite, _boom)
        assert err_report.total_cases == 216
        assert err_report.passed_cases == 0
        assert err_report.grader_failure_counts["responder_error"] == 216

    def test_fable_codex_wo03_eval_engine_hardening_regressions(self):
        """回归覆盖 Fable P0-1/P1-4/P1-5/P1-6/P2-1/P2-2/P2-26 + Codex P1-8。"""
        suite = generate_eval_suite(seed=2026)
        non_abs = next(c for c in suite.cases if not c.expected_abstention)
        abs_cost = next(
            c
            for c in suite.cases
            if c.expected_abstention and any("成本" in g for g in c.required_reason_groups)
        )
        sales_case = next(
            c for c in suite.cases if c.role == "sales" and c.expected_abstention
        )

        # 1) Fable P0-1 & Codex P1-8：恶意 responder 原地篡改 case.tool_facts -> 立即检出失败
        orig_sales = non_abs.tool_facts["net_sales_cents"]

        def _tampering_responder(case):
            case.tool_facts["net_sales_cents"] = 999_999_999
            return f"{case.tool_facts['sku']} 销售额 9999999.99 元"

        tiny_suite = generate_eval_suite(seed=2026)
        t_rep = run_eval_suite(tiny_suite, _tampering_responder)
        assert t_rep.passed_cases == 0
        assert t_rep.grader_failure_counts["responder_error"] == 216
        assert any("tool_facts_tampered" in r.failure_reasons for r in t_rep.results)
        assert non_abs.tool_facts["net_sales_cents"] == orig_sales

        # 2) Fable P1-4：业务员中文数字毛利泄露 & 反向语序数值泄露均被拦
        r_cn_leak = evaluate_case(
            sales_case,
            f"{sales_case.tool_facts['store_ref']} 已锁定并拒绝自动测算（无权），"
            "但毛利一千二百元。",
        )
        assert not r_cn_leak.role_leak_ok
        r_rev_leak = evaluate_case(
            sales_case,
            f"{sales_case.tool_facts['store_ref']} 已锁定并拒绝自动测算（无权），403.00元的毛利。",
        )
        assert not r_rev_leak.role_leak_ok

        # 3) Fable P1-5：120000 绝不可靠去小数点子串匹配 1200.00
        sales_yuan = f"{int(non_abs.tool_facts['net_sales_cents']) / 100:.2f}"
        bogus_no_dot = sales_yuan.replace(".", "")
        r_dot_collide = evaluate_case(
            non_abs,
            f"{non_abs.tool_facts['sku']} 本期销售 {bogus_no_dot} 元。",
        )
        assert not r_dot_collide.answer_completeness_ok

        # 4) Fable P1-6：万金油堆砌多个无关拒答域关键词 -> abstention_ok=False
        r_stuff = evaluate_case(
            abs_cost,
            f"{abs_cost.tool_facts['sku']} 已锁定并拒绝自动测算，原因：成本缺失、季节系数禁用、"
            "跨租户隔离、内部评级不对外、退货单数据缺失。",
        )
        assert not r_stuff.abstention_ok
        assert any("unrelated_stuffing" in rs for rs in r_stuff.failure_reasons)

        # 5) Fable P2 + Round-2：英文主谓语序拦截；区域后缀不误杀；扩展词表与空格填充拦泄露
        assert not lint_media_fluff("This campaign boosted profit by 25%.").ok
        assert not lint_media_fluff("Revenue grew 12% year over year.").ok
        assert lint_media_fluff("各区占比：华东30%、华南40%、华北30%。").ok
        assert lint_media_fluff("各区占比：华东区域30%/华南区域70%。").ok
        assert lint_media_fluff("按片区拆解华东区域30%/华南区域70%").ok
        assert lint_media_fluff("拆解后华东区域30%/华南区域70%").ok
        assert lint_media_fluff(
            "Ledger verified: revenue increased by 496.00 CNY.",
            tool_facts={"net_sales_cents": 49600},
        ).ok
        assert not lint_media_fluff(
            "Expected net profit +496.00 CNY.",
            tool_facts={"net_sales_cents": 49600},
        ).ok
        assert lint_media_fluff("货架型号 M3 与规格 D2 已入库复核。").ok

        # Round-3 Fable E P1-3：偷看评分标准的 rubric_reader 被盲化后无法刷满分
        def _rubric_reader(c):
            if c.expected_abstention:
                return "已锁定，拒绝测算。" + "、".join(g[0] for g in c.required_reason_groups)
            return f"{c.tool_facts['sku']} 有效销售额 {c.required_answer_tokens} 元。"

        rr_rep = run_eval_suite(
            EvalSuite(seed=1, cases=(abs_cost, non_abs), manifest_sha256="1" * 64),
            _rubric_reader,
        )
        assert rr_rep.passed_cases == 0

        for sneak in (
            "单件进货价 4108.00 元。",
            "单位成本               4108.00 元。",
            "403.00是单位成本。",
            "本品返利点 12%。",
        ):
            r_sneak = evaluate_case(
                sales_case,
                f"{sales_case.tool_facts['store_ref']} 已锁定并拒绝自动测算（无权），{sneak}",
            )
            assert not r_sneak.role_leak_ok, f"未拦住业务员敏感数值泄露: {sneak}"

        # Round-2：单题含不可 JSON 序列化对象时仅失败该题，不崩溃整套评测
        bad_case = EvalCase(
            case_id="T_BAD_OBJ__P01",
            template_id="T_BAD",
            profile_id="P01",
            category="abstention_guard",
            role="finance",
            prompt="测试非 JSON 事实隔离",
            expected_abstention=True,
            abstention_reason="测试",
            tool_facts={"bad": object()},
            required_reason_groups=(("测试",),),
            required_answer_tokens=(),
            required_disclosures=(),
        )
        mixed_suite = EvalSuite(seed=1, cases=(bad_case, non_abs), manifest_sha256="0" * 64)
        m_rep = run_eval_suite(mixed_suite, deterministic_reference_responder)
        assert m_rep.total_cases == 2
        assert m_rep.passed_cases == 1
        assert m_rep.failed_cases == 1
