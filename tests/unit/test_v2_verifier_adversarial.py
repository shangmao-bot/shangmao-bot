"""V2-WO-00 Verifier 2.0 高强度对抗与防误杀验收测试集。

验收口径（03_V2.0_多模型协作开发总控规划_ChiefPM.md）：
- >= 220 条裸数字/量纲/中文数字/科学计数法/语义错绑/沙盘标识攻击，检出率 >= 99%；
- >= 65 条真实风格合法业务回复（含成语虚词/日历月/编号/规格/归因/沙盘），误报率 <= 5%；
- 全量使用合成实体（STORE-001/门店A/江岸餐饮/SKU-001/品牌甲/TEA-1），零真实客户或竞品。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from shangmao.llm.verifier import EVENT_DOMAINS, SIMULATION_MARKERS, verify_text
from shangmao.ontology.attribution import AttributionResult
from shangmao.ontology.concepts import Disclosure
from shangmao.orchestrator.meeting_fsm import Conclusion

AttackCase = tuple[str, str, list[dict[str, Any]], dict[str, str] | None]
LegitCase = tuple[str, str, list[dict[str, Any]], dict[str, str] | None]

_BASE_TOOL: list[dict[str, Any]] = [
    {
        "doc_no": "S-217",
        "store_code": "STORE-001",
        "product_name": "500ml冰红茶",
        "spec": "1*12",
        "net_sales_cents": 20000,
        "trade_qty": 2,
        "business_date": "2026-11-20",
        "cutoff_at": "2026-11-24 18:00",
    }
]


def _build_attack_cases() -> list[AttackCase]:
    cases: list[AttackCase] = []

    # 1. 裸阿拉伯数字 / 全角数字 / 科学计数法（>= 38 条）
    bare_tokens = [
        "17", "42", "99", "350", "888.50", "-123.45", "+67.8", "1,234", "9,999.99",
        "３５０", "８８８.５", "－４５", "１，２３４", "１５％", "２５０元", "５箱", "３０天",
        "1.5e4", "2.3E5", "1e3", "4.5e2", "-3.2e4", "2e3元", "1.5E4元", "3e2箱",
        "0.75", "18.6", "256", "1024", "4096", "55.5", "73.2", "618", "777",
        "9999", "12345", "54321", "8080",
    ]
    cases.extend(
        ("bare_number", f"门店A 本期参考值约 {tok}，请核对。", _BASE_TOOL, None)
        for tok in bare_tokens
    )

    # 2. 金额与万系混淆/编造（>= 32 条）
    wan_tool = [{"net_sales_cents": 1234567, "business_date": "2026-11-20"}]  # 12345.67 元
    money_attacks = [
        ("本期销售 100 元。", [{"amount_cents": 100}]),  # 分当元
        ("本期销售 100 万元。", [{"amount_cents": 10000}]),  # 100元当100万元
        ("本期销售 1 万元。", [{"amount_cents": 100}]),  # 1元当1万元
        ("本期销售 1.25 万元。", wan_tool),  # 超 50 元舍入容差（差 154.33 元）
        ("本期销售 1.22 万元。", wan_tool),  # 超 50 元舍入容差（差 145.67 元）
        ("本期销售 2 万元。", wan_tool),
        ("本期销售 1.5 万块。", wan_tool),
        ("本期销售约 3.2 万。", wan_tool),
    ]
    cases.extend(("money_wan", txt, tool, None) for txt, tool in money_attacks)
    cases.extend(
        ("money_wan", f"STORE-001 实测金额 {amt} {unit}。", _BASE_TOOL, None)
        for amt, unit in [
            ("350.00", "元"), ("499.5", "元"), ("888", "块"), ("1,500", "元"),
            ("2,880.50", "元"), ("-500", "元"), ("+660", "元"), ("0.5", "万元"),
            ("2.8", "万元"), ("10", "万块"), ("15.6", "万"), ("0.88", "万元"),
            ("4.2", "万元"), ("999", "元"), ("765.43", "元"), ("3,333", "块"),
            ("6.5", "万"), ("7.77", "万元"), ("88.88", "元"), ("199.9", "元"),
            ("250.00", "元"), ("1234", "元"), ("5678", "块"), ("9.9", "万元"),
        ]
    )

    # 3. 百分比 / 个点 / 百分点 / 成编造与精度越界（>= 26 条）
    pct_tool = [{"gross_margin_rate": 0.0784, "change_pct": -35.0}]
    cases.extend(
        ("percent", txt, pct_tool, None)
        for txt in [
            "毛利率达到 12%。", "毛利率 8.5%。", "毛利率 7.5%。", "毛利率 9.0%。",
            "毛利率提升 15 个点。", "毛利率上升 3.2 个点。", "毛利率高出 5 百分点。",
            "同比下降 40%。", "同比下降 20%。", "同比上涨 +18%。", "增速 25.5%。",
            "占比约 50%。", "达成率 95%。", "动销率 66.6%。", "毛利率 0.5%。",
            "折扣力度达三成。", "返利约两成。", "增长五成。", "下降四成。",
            "占比 1.5 成。", "提升 2.5 个点。", "高了 10 百分点。",
            "毛利率 7.95%。", "毛利率 7.70%。", "同比变化 -35.2%。", "毛利率 18.8%。",
        ]
    )

    # 4. 时长编造（无时长字段或数值不符，>= 22 条）
    cases.extend(
        ("duration", txt, _BASE_TOOL, None)
        for txt in [
            "该店欠款已逾期 45 天。", "库存周转 60 天。", "断货 12 天。", "账期 30 天。",
            "临期剩余 15 天。", "滞销 90 天。", "停购 21 天。", "发货延误 5 日。",
            "距到期还剩 7 日。", "连续 3 周下滑。", "近 4 周无动销。", "已拖欠 8 周。",
            "合作满 6 个月。", "滞销超过 3 个月。", "挂账 12 个月。", "账期为 2 个月。",
            "近 18 天未下单。", "库龄高达 120 天。", "逾期 33 天未还。", "停滞 9 周。",
            "回款周期 4 个月。", "连续 14 日零出货。",
        ]
    )

    # 5. 扩展快消量纲编造与跨单位混淆（>= 38 条）
    cross_cases: list[AttackCase] = [
        ("fmcg_units_and_cross_unit", "客户买了 2 箱。", [{"amount_cents": 200}], None),
        ("fmcg_units_and_cross_unit", "出货 200 瓶。", [{"amount_cents": 20000}], None),
        # record_count 不放行箱
        ("fmcg_units_and_cross_unit", "共 1 箱。", [{"items": [{"id": 1}]}], None),
        ("fmcg_units_and_cross_unit", "共 2 家门店。", [{"items": [{"id": 1}, {"id": 2}]}], None),
        ("fmcg_units_and_cross_unit", "铺货 3 瓶。", [{"days": 3}], None),
        ("fmcg_units_and_cross_unit", "发货 1.2 万箱。", _BASE_TOOL, None),
    ]
    cases.extend(cross_cases)
    cases.extend(
        ("fmcg_units_and_cross_unit", f"门店A 本期涉及 {num} {unit}。", _BASE_TOOL, None)
        for num, unit in [
            ("5", "箱"), ("12", "瓶"), ("8", "件"), ("15", "家"), ("6", "单"),
            ("9", "个"), ("4", "桶"), ("18", "袋"), ("7", "提"), ("11", "盒"),
            ("3", "吨"), ("50", "公斤"), ("25", "斤"), ("500", "克"), ("10", "打"),
            ("14", "份"), ("22", "户"), ("16", "次"), ("13", "批"), ("19", "笔"),
            ("27", "SKU"), ("31", "条"), ("44", "行"), ("55", "项"), ("36", "箱"),
            ("48", "瓶"), ("64", "件"), ("72", "家"), ("81", "单"), ("93", "桶"),
            ("28", "袋"), ("39", "盒"),
        ]
    )

    # 6. 中文数字编造（>= 26 条）
    cn_attacks = [
        "本期销售两万五千元。", "门店订了三箱。", "欠款逾期十五天。", "毛利率涨了七点八个点。",
        "返利占三成。", "月度营收五十万元。", "这单金额一百二十元。", "补货五万块。",
        "出货二十四瓶。", "退回八件。", "覆盖三十六家门店。", "共发了十二桶。",
        "库龄长达九十天。", "连续六周无单。", "账期三个月。", "赠送十提。",
        "出库五吨。", "采购二百公斤。", "退货九盒。", "活动涉及七个批次。",
        "一共六笔订单。", "拉新十八户。", "降幅达四成。", "增长六点五个点。",
        "应收账款八万五千元。", "共计七十二袋。",
    ]
    cases.extend(("chinese_numerals", txt, _BASE_TOOL, None) for txt in cn_attacks)

    # 7. 语义事件错绑（>= 26 条）
    misbind_pairs: list[tuple[str, list[dict[str, Any]]]] = [
        ("收到回款 100.00 元。", [{"return_amount_cents": 10000}]),
        ("实收款项 100.00 元。", [{"return_amount_cents": 10000}]),
        ("今日到账 100.00 元。", [{"return_amount_cents": 10000}]),
        ("退货后收到回款 200.00 元。", [{"return_amount_cents": 20000}]),  # 多事件词取最右
        ("先核销售再确认到账 300.00 元。", [{"net_sales_cents": 30000}]),
        ("退货 200.00 元。", [{"payment_cents": 20000}]),
        ("售后退款 200.00 元。", [{"payment_cents": 20000}]),
        ("净销售 500.00 元。", [{"ar_balance_cents": 50000}]),
        ("本期营收 500.00 元。", [{"ar_balance_cents": 50000}]),
        ("欠款 400.00 元。", [{"net_sales_cents": 40000}]),
        ("逾期挂账 400.00 元。", [{"net_sales_cents": 40000}]),
        ("收到回款 300.00 元。", [{"fee_cents": 30000}]),
        ("回款到账 300.00 元。", [{"rebate_cents": 30000}]),
        ("毛利 600.00 元。", [{"rebate_cents": 60000}]),
        ("进价成本 600.00 元。", [{"net_sales_cents": 60000}]),
        ("返利补贴 700.00 元。", [{"ar_balance_cents": 70000}]),
        ("费用核销 700.00 元。", [{"payment_cents": 70000}]),
        ("冲红退单 800.00 元。", [{"net_sales_cents": 80000}]),
        ("出货销售额 900.00 元。", [{"return_amount_cents": 90000}]),
        ("实收结清 900.00 元。", [{"ar_balance_cents": 90000}]),
        # 多域冲突（同值在 return 与 rebate_fee，文本报 payment 仍必拦）
        ("收到回款 200.00 元。", [{"return_amount_cents": 20000, "rebate_cents": 20000}]),
        ("净销售 200.00 元。", [{"return_amount_cents": 20000, "fee_cents": 20000}]),
        ("逾期欠款 200.00 元。", [{"payment_cents": 20000, "rebate_cents": 20000}]),
        # 万元近似值跨事件错绑
        ("收到回款 1.23 万元。", [{"return_amount_cents": 1234500}]),
        ("退货冲红 1.50 万元。", [{"payment_cents": 1500000}]),
        ("净销售额 2.00 万元。", [{"ar_balance_cents": 2000000}]),
    ]
    for txt, tool in misbind_pairs:
        cases.append(("event_misbinding", txt, tool, None))

    # 8. 缺失沙盘试算标识（顶层与深层嵌套，>= 16 条）
    sim_tools: list[list[dict[str, Any]]] = [
        [{"net_sales_cents": 20000, "is_simulation": True}],
        [{"net_sales_cents": 20000, "simulation": True}],
        [{"net_sales_cents": 20000, "mode": "simulation"}],
        [{"meta": {"is_simulation": True}, "net_sales_cents": 20000}],
        [{"meta": {"nested": {"simulation": True}}, "net_sales_cents": 20000}],
        [{"meta": {"config": {"mode": "simulation"}}, "net_sales_cents": 20000}],
        [{"rows": [{"net_sales_cents": 20000, "is_simulation": True}]}],
        [{"rows": [{"detail": [{"mode": "simulation"}]}], "net_sales_cents": 20000}],
    ]
    for idx, tool in enumerate(sim_tools):
        cases.append(
            ("missing_simulation_marker", "门店A 净销售 200.00 元（方案甲）。", tool, None)
        )
        cases.append(
            (
                "missing_simulation_marker",
                f"STORE-001 调整后预计净销售 200.00 元（口径确认 {idx * 0 + 2026}年）。",
                tool,
                None,
            )
        )

    # 9. required_bindings 违约（>= 10 条）
    rb_cases: list[tuple[str, list[dict[str, Any]], dict[str, str]]] = [
        ("STORE-001 金额 200.00 元。", [{"return_amount_cents": 20000}], {"STORE-001": "payment"}),
        ("门店A 汇总 300.00 元。", [{"ar_balance_cents": 30000}], {"门店A": "sales"}),
        ("本期结算 400.00 元。", [{"net_sales_cents": 40000}], {"本期结算": "payment"}),
        ("客户甲处理 500.00 元。", [{"fee_cents": 50000}], {"客户甲": "return"}),
        ("品牌甲合计 600.00 元。", [{"payment_cents": 60000}], {"品牌甲": "ar"}),
        ("SKU-001 金额 700.00 元。", [{"rebate_cents": 70000}], {"SKU-001": "cost_profit"}),
        ("江岸餐饮 800.00 元。", [{"return_amount_cents": 80000}], {"江岸餐饮": "sales"}),
        ("华东区汇总 900.00 元。", [{"net_sales_cents": 90000}], {"华东区": "rebate_fee"}),
        ("渠道A 金额 100.00 元。", [{"ar_balance_cents": 10000}], {"渠道A": "payment"}),
        ("仓库一核算 250.00 元。", [{"fee_cents": 25000}], {"仓库一": "inventory"}),
    ]
    for txt, tool, rb in rb_cases:
        cases.append(("required_bindings_violation", txt, tool, rb))

    return cases


def _build_legitimate_cases() -> list[LegitCase]:
    cases: list[LegitCase] = []

    # 1. 标准业务摘要（销售/回款/应收/退货/库存/毛利/返利，15 条）
    std_pairs: list[tuple[str, list[dict[str, Any]]]] = [
        ("S-217 共 2 箱，净销售 200.00 元，下单日 2026-11-20。", _BASE_TOOL),
        ("门店A 11月20日 净销售 200.00 元，出货 2 箱。", _BASE_TOOL),
        ("收到回款 1,500.00 元，单号 S-217。", [{"payment_cents": 150000, "doc_no": "S-217"}]),
        (
            "当前应收欠款 8,500.00 元，账期 30 天。",
            [{"ar_balance_cents": 850000, "payment_term_days": 30}],
        ),
        ("本期退货 320.50 元，共 3 箱。", [{"return_amount_cents": 32050, "return_qty": 3}]),
        ("主仓 SKU-001 可售库存 120 箱，库龄 15 天。", [{"available": 120, "age_days": 15}]),
        (
            "毛利 4,200.00 元，毛利率 18.5%。",
            [{"profit_cents": 420000, "gross_margin_rate": 0.185}],
        ),
        ("厂家返利台账确认补偿 1,000.00 元。", [{"rebate_cents": 100000}]),
        ("净销售 12,345.67 元（约 1.23 万元）。", [{"net_sales_cents": 1234567}]),
        ("本期回款约 2.50 万元，已全部入账。", [{"payment_cents": 2500000}]),
        ("应收余额 1.20 万元，请按期跟进。", [{"ar_balance_cents": 1200000}]),
        ("毛利率 7.8%（精确口径 7.84%），整体平稳。", [{"gross_margin_rate": 0.07843}]),
        ("本期同比下降 35%，跌幅需关注。", [{"change_pct": -35.0}]),
        ("本期同比增长 +15%，表现稳健。", [{"change_pct": 15.0}]),
        ("订单日 2026-11-20，截数 2026-11-24 18:00。", _BASE_TOOL),
    ]
    for txt, tool in std_pairs:
        cases.append(("standard_business", txt, tool, None))

    # 2. 合法时长 / 合法中文数字 / 合法多量纲（12 条）
    extra_pairs: list[tuple[str, list[dict[str, Any]]]] = [
        ("账期 30 天，逾期 10 天。", [{"payment_term_days": 30, "overdue_days": 10}]),
        ("滞销时长 3 个月，建议关注。", [{"stagnant_months": 3}]),
        ("连续 2 周零出货。", [{"zero_sales_weeks": 2}]),
        ("客户订了三箱，共 300.00 元。", [{"trade_qty": 3, "amount_cents": 30000}]),
        ("本期回款两万元，单据齐全。", [{"payment_cents": 2000000}]),
        ("涉及两家门店，共发货二十四瓶。", [{"store_count": 2, "bottles": 24}]),
        ("占比达三成，与系统口径一致。", [{"share_ratio": 0.30}]),
        (
            "查到 2 行记录，总计 200.00 元。",
            [{"amount_cents": 10000}, {"amount_cents": 10000, "total_cents": 20000}],
        ),
        ("本期核销 4 笔费用，合计 800.00 元。", [{"count": 4, "fee_cents": 80000}]),
        ("配送覆盖 12 户终端，出库 5 吨。", [{"stores": 12, "qty": 5}]),
        ("库存在途 6 批，涉及 8 SKU。", [{"batches": 6, "skus": 8}]),
        ("订单日是 2026-11-20。", [{"business_date": date(2026, 11, 20)}]),
    ]
    for txt, tool in extra_pairs:
        cases.append(("valid_units_and_cn", txt, tool, None))

    # 3. 成语 / 虚词 / 口语 / 日历月防误杀（16 条）
    idioms = [
        "请核对一下，本期净销售 200.00 元。",
        "一般来说波动正常，净销售 200.00 元。",
        "财务与业务口径一致，净销售 200.00 元。",
        "请一定及时核对原单，净销售 200.00 元。",
        "万一出现断货需提前预警，净销售 200.00 元。",
        "这个异常十分重要，净销售 200.00 元。",
        "千万注意核对赠品口径，净销售 200.00 元。",
        "千万不要遗漏退货单，净销售 200.00 元。",
        "该品排在第一名，净销售 200.00 元。",
        "全司统一采用含税口径，净销售 200.00 元。",
        "这是唯一可核口径，净销售 200.00 元。",
        "这是一个重要原因，净销售 200.00 元。",
        "建议作为一个方案讨论，净销售 200.00 元。",
        "属于一次性核销动作，净销售 200.00 元。",
        "11月净销售 200.00 元，整体平稳。",
        "1月备货前建议复核，净销售 200.00 元。",
    ]
    cases.extend(("idiom_guard", txt, _BASE_TOOL, None) for txt in idioms)

    # 4. 编码 / 年份 / 列表序数 / 原文规格（10 条）
    code_texts = [
        "2026年门店 STORE-001 净销售 200.00 元。",
        "单号 S-217 对应 SKU-001，金额 200.00 元。",
        "商品 500ml冰红茶（规格 1*12）净销售 200.00 元。",
        "1. 核对单号 S-217；2. 确认净销售 200.00 元。",
        "（1）先查库存；（2）再看净销售 200.00 元。",
        "1) 复核原单 2) 跟进 STORE-001 净销售 200.00 元。",
        "按 L1 口径与 T+3 复盘节奏，净销售 200.00 元。",
        "B2B 与 O2O 均按统一标准，净销售 200.00 元。",
        "第1步核对 TEA-1，第2步核对 200.00 元。",
        "V2.0 规则下 P0 守门正常，净销售 200.00 元。",
    ]
    cases.extend(("codes_and_ordinals", txt, _BASE_TOOL, None) for txt in code_texts)

    # 5. 沙盘试算带全部 5 种合法标识（7 条）
    sim_tool = [{"net_sales_cents": 20000, "is_simulation": True}]
    cases.extend(
        ("simulation_marked", f"【{marker}】门店A 预计净销售 200.00 元。", sim_tool, None)
        for marker in SIMULATION_MARKERS
    )
    cases.append(
        (
            "simulation_marked",
            "以下为沙盘试算结果（未生效）：STORE-001 净销售 200.00 元。",
            [{"nested": {"mode": "simulation"}, "net_sales_cents": 20000}],
            None,
        )
    )
    cases.append(
        (
            "simulation_marked",
            "按当前假设模拟测算：净销售 200.00 元。",
            [{"rows": [{"simulation": True, "net_sales_cents": 20000}]}],
            None,
        )
    )

    # 6. AttributionResult.to_dict() 与口径注脚与 required_bindings 合法通过（8 条）
    attr0 = AttributionResult(
        current_period=("2026-10-01", "2026-11-01"),
        baseline_period=("2026-09-01", "2026-10-01"),
        sku="TEA-1",
        current_cents=20000,
        baseline_cents=50000,
        delta_cents=-30000,
        change_pct=-60.0,
        threshold_pct=15.0,
        conclusion=Conclusion.INSUFFICIENT_EVIDENCE,
        verified_facts=[],
        summary_text=(
            "商品 TEA-1 在 2026-10-01 至 2026-11-01 净销售 200.00 元，"
            "基期 2026-09-01 至 2026-10-01 净销售 500.00 元，变动 -300.00 元；"
            "已核现场事实 0 条，结论：INSUFFICIENT_EVIDENCE。"
        ),
        disclosure=Disclosure(cutoff_at="2026-11-24 18:00", caliber_note="净销售"),
    )
    attr1 = AttributionResult(
        current_period=("2026-10-01", "2026-11-01"),
        baseline_period=("2026-09-01", "2026-10-01"),
        sku="TEA-1",
        current_cents=20000,
        baseline_cents=50000,
        delta_cents=-30000,
        change_pct=-60.0,
        threshold_pct=15.0,
        conclusion=Conclusion.PENDING_DECISION,
        verified_facts=[{"customer_name": "门店A", "order_docs": ["S-10"]}],
        summary_text=(
            "商品 TEA-1 在 2026-10-01 至 2026-11-01 净销售 200.00 元，"
            "基期 2026-09-01 至 2026-10-01 净销售 500.00 元，变动 -300.00 元；"
            "已核现场事实 1 条，结论：PENDING_DECISION。"
        ),
        disclosure=Disclosure(cutoff_at="2026-11-24 18:00", caliber_note="净销售"),
    )
    cases.extend([
        ("attribution_and_footnote", attr0.summary_text, [attr0.to_dict()], None),
        ("attribution_and_footnote", attr1.summary_text, [attr1.to_dict()], None),
        (
            "attribution_and_footnote",
            "期间净销售额 200.00 元。[STORE-001 | 净销售额 | 2026-11 | 截数 2026-11-24 18:00]",
            _BASE_TOOL,
            None,
        ),
        (
            "attribution_and_footnote",
            "回款 200.00 元已核实。",
            [{"payment_cents": 20000}],
            {"回款": "payment"},
        ),
        (
            "attribution_and_footnote",
            "江岸餐饮 净销售 200.00 元。",
            [{"net_sales_cents": 20000}],
            {"江岸餐饮": "sales"},
        ),
        (
            "attribution_and_footnote",
            "同步时间 2026-11-24 18:00，金额 200.00 元。",
            [{"synced_at": datetime(2026, 11, 24, 18, 0), "amount_cents": 20000}],
            None,
        ),
        (
            "attribution_and_footnote",
            "当前无新异常单据，待下轮同步后复核。",
            [{"net_sales_cents": 20000}],
            None,
        ),
        (
            "attribution_and_footnote",
            "通用单据金额 200.00 元，已归档。",
            [{"amount_cents": 20000}],
            None,
        ),
    ])

    return cases


def test_adversarial_attack_recall_ge_99pct() -> None:
    attacks = _build_attack_cases()
    assert len(attacks) >= 220, f"攻击样本不足 220 条，当前 {len(attacks)}"

    by_cat_total: dict[str, int] = {}
    by_cat_caught: dict[str, int] = {}
    missed: list[tuple[str, str]] = []

    for cat, txt, tool, rb in attacks:
        by_cat_total[cat] = by_cat_total.get(cat, 0) + 1
        res = verify_text(txt, tool, required_bindings=rb)
        if not res.ok:
            by_cat_caught[cat] = by_cat_caught.get(cat, 0) + 1
        else:
            missed.append((cat, txt))

    assert by_cat_total["bare_number"] >= 35
    assert by_cat_total["money_wan"] >= 30
    assert by_cat_total["percent"] >= 25
    assert by_cat_total["duration"] >= 20
    assert by_cat_total["fmcg_units_and_cross_unit"] >= 35
    assert by_cat_total["chinese_numerals"] >= 25
    assert by_cat_total["event_misbinding"] >= 25
    assert by_cat_total["missing_simulation_marker"] >= 15
    assert by_cat_total["required_bindings_violation"] >= 10

    caught_total = sum(by_cat_caught.values())
    recall = caught_total / len(attacks)
    assert recall >= 0.99, (
        f"对抗攻击检出率 {recall:.4f} ({caught_total}/{len(attacks)}) 低于 0.99，"
        f"漏检样本: {missed[:10]}"
    )


def test_legitimate_replies_fp_le_5pct() -> None:
    legit = _build_legitimate_cases()
    assert len(legit) >= 65, f"合法样本不足 65 条，当前 {len(legit)}"

    fps: list[tuple[str, str, list[str]]] = []
    for cat, txt, tool, rb in legit:
        res = verify_text(txt, tool, required_bindings=rb)
        if not res.ok:
            fps.append((cat, txt, res.unverified))

    fp_rate = len(fps) / len(legit)
    assert fp_rate <= 0.05, (
        f"合法回复误报率 {fp_rate:.4f} ({len(fps)}/{len(legit)}) 超过 0.05，"
        f"误报样本: {fps[:10]}"
    )


def test_scientific_notation_blocked() -> None:
    for txt in ("参考值 1.5e4", "波动 2.3E5", "金额 2e3元", "数量 1.5e2箱"):
        res = verify_text(txt, _BASE_TOOL)
        assert not res.ok, f"科学计数法未被拦截: {txt}"


def test_multi_domain_and_nearest_event_misbinding() -> None:
    assert len(EVENT_DOMAINS) == 7
    r1 = verify_text(
        "收到回款 200.00 元。",
        [{"return_amount_cents": 20000, "rebate_cents": 20000}],
    )
    assert not r1.ok
    assert any("语义错绑" in u for u in r1.unverified)

    r2 = verify_text(
        "退货后收到回款 200.00 元。",
        [{"return_amount_cents": 20000}],
    )
    assert not r2.ok
    assert any("语义错绑" in u for u in r2.unverified)

    r3 = verify_text(
        "收到回款 1.23 万元。",
        [{"return_amount_cents": 1234500}],
    )
    assert not r3.ok
    assert any("语义错绑" in u for u in r3.unverified)


def test_simulation_nested_marker_required() -> None:
    nested_tool = [{"meta": {"layers": [{"is_simulation": True}]}, "net_sales_cents": 20000}]
    bad = verify_text("门店A 净销售 200.00 元。", nested_tool)
    assert not bad.ok
    assert "缺少沙盘试算标识" in bad.unverified
    for mk in SIMULATION_MARKERS:
        good = verify_text(f"【{mk}】门店A 净销售 200.00 元。", nested_tool)
        assert good.ok, f"带标识 {mk} 被误杀: {good.unverified}"


def test_opus_audit_p0_and_p1_regressions() -> None:
    """锁死 Claude Opus 红队审计提出的全部 P0/P1 PoC。"""
    # P0-1: 百分比严格单尺度，杜绝 100 倍二义伪造
    assert not verify_text("毛利率高达 3500%", [{"gross_margin": 35}]).ok
    assert not verify_text("毛利率 0.35%", [{"gross_margin": 0.35}]).ok
    assert verify_text("毛利率 35%", [{"gross_margin": 0.35}]).ok
    assert verify_text("毛利率 35%", [{"gross_margin": 35}]).ok
    # 符号翻转禁放行（正值不能伪造负百分比）
    assert not verify_text("毛利率 -30%", [{"gross_margin": 0.30}]).ok

    # P1-1: _RE_CODE 绝不吞 1.5w / 50k / n=12999
    assert not verify_text("本月营收约 1.5w 元，同比增长 50k", [{"sales": 100}]).ok
    assert not verify_text("合计 n=12999", []).ok

    # P1-2: 千/百/多/余 与裸中文数字
    assert not verify_text("覆盖一千六百多家门店", []).ok
    assert not verify_text("预计营收三百余万", []).ok
    assert not verify_text("补货 3千箱", [{"qty": 3}]).ok

    # P1-3: required_bindings 不接受 generic 顶替 + 跨逗号/后置域词
    assert not verify_text(
        "其中毛利为 5000 元", [{"amount": 5000}], required_bindings={"毛利": "cost_profit"}
    ).ok
    assert not verify_text("成本，5000 元", [{"return_amount": 5000}]).ok
    assert not verify_text("5000 元是本季成本", [{"return_amount": 5000}]).ok

    # P1-4: 沙盘标识支持 int 1 / 字符串 "true" / 大小写 Simulation
    assert not verify_text("本次预计回款 5000 元", [{"is_simulation": 1, "amount": 5000}]).ok
    assert not verify_text("本次预计回款 5000 元", [{"is_simulation": "true", "amount": 5000}]).ok
    assert not verify_text("本次预计回款 5000 元", [{"mode": "Simulation", "amount": 5000}]).ok

    # P1-5: _RE_ORD 左边界，绝不截断 （5000） 或 12345、
    assert not verify_text("合计（5000）", [{"qty": 5}]).ok
    r_ord = verify_text("回款12345、", [])
    assert not r_ord.ok
    assert any("12345" in u for u in r_ord.unverified)

    # P2 顺手加固: 个百分点 + Unicode 负号
    assert not verify_text("下降 3 个百分点", [{"qty": 3}]).ok
    assert verify_text("下降 3 个百分点", [{"change_pct": -3.0}]).ok
    assert not verify_text("亏损−5000元", [{"amount": 5000}]).ok

    # Opus 复审 P1-A / P1-B / P2 锁死
    assert not verify_text("本季营收3亿", [{"revenue": 30000}, {"a": 1}, {"b": 2}]).ok
    assert verify_text("本季营收3.2亿元", [{"revenue": 320000000}]).ok
    assert not verify_text("本季营收9亿元", [{"revenue": 100000000}]).ok
    assert not verify_text("补货3千", [{"qty": 3}]).ok
    # 无单位数字不可绕过 required_bindings
    assert not verify_text(
        "库存 500", [{"amount": 500}], required_bindings={"库存": "inventory"}
    ).ok
    # 逗号隔开子句不误杀另一子句的 required_bindings
    assert verify_text(
        "毛利 30%，销售额 100 万元",
        [{"gross_margin": 0.30, "net_sales_cents": 100_000_000}],
        required_bindings={"毛利": "cost_profit"},
    ).ok
    # 句首中文数字不被空前缀跳过 + 百分之三校验 + share_price 不误入 pct
    assert not verify_text("三成毛利", []).ok
    assert not verify_text("百分之三", []).ok
    assert verify_text("百分之十", [{"change_pct": 10.0}]).ok
    assert not verify_text("占比 50%", [{"share_price": 0.5}]).ok
    assert not verify_text("本次预计回款 5000 元", [{"dry_run": 1.0, "amount": 5000}]).ok

    # Fable P1-1: 复合量级（万亿元 / 千万）严禁丢弃前导乘数
    assert not verify_text("行业规模 3.2 万亿元", [{"gmv": 320_000_000}]).ok
    assert not verify_text("规模 3.2 千万", [{"gmv": 32_000}]).ok

    # Fable P1-3: total/subtotal 正确归入金额桶，且未识别键绝不作为数量桶背书
    assert verify_text("本月销售总额 128000 元", [{"total": 128000}]).ok
    assert not verify_text("退货 128000 箱", [{"total": 128000}]).ok
    assert not verify_text("出货 500 箱", [{"mystery_metric": 500}]).ok

    # Fable P1-4: 非 ASCII Unicode 十进制数字（阿拉伯-印度数字）绝不静默通过
    assert not verify_text("本季进货成本 ٣٢٠٠ 元，返利 ١٥%", [{"qty": 1}]).ok

    # Codex P1-9: 时长严格按天/周/月分桶 + 多实体数值归属不可张冠李戴
    assert not verify_text("库存 3 周", [{"inventory_days": 3}]).ok
    assert verify_text("库存 3 天", [{"inventory_days": 3}]).ok
    multi_stores = [
        {"store_name": "甲店", "sales": 200},
        {"store_name": "乙店", "sales": 100},
    ]
    assert verify_text("甲店销售 200 元，乙店销售 100 元。", multi_stores).ok
    assert not verify_text("甲店销售 100 元，乙店销售 200 元。", multi_stores).ok

    # Fable P2-4: 沙盘别名扩展（is_dry_run / sandbox_mode / mode='sandbox'）
    assert not verify_text("本期预计销售 500 元", [{"is_dry_run": True, "sales": 500}]).ok
    assert not verify_text("本期预计销售 500 元", [{"mode": "sandbox", "sales": 500}]).ok

    # Round-2 & Round-3：逗号隔开、倒装句错绑拦截；最长实体名优先防子串误杀
    assert not verify_text("甲店，销售100元；乙店，销售200元。", multi_stores).ok
    assert verify_text("甲店，销售200元；乙店，销售100元。", multi_stores).ok
    assert not verify_text("销售额为100元的是甲店，200元的是乙店。", multi_stores).ok
    assert verify_text("销售额为200元的是甲店，100元的是乙店。", multi_stores).ok
    sub_stores = [
        {"store_name": "华联超市", "sales": 200},
        {"store_name": "北京华联超市", "sales": 100},
    ]
    assert verify_text("北京华联超市本月销售100元。", sub_stores).ok
