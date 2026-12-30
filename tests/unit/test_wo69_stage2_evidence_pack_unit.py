"""WO-69 阶段 2 单元测试：EvidencePack、9 类红队攻击语料、原位遮蔽与 P0-A 引用算术。

严格覆盖 Claude Opus 5.5 R1 全部 9 类攻击向量 + R2 P0-A/P0-C/P1-5/P1-7 要求：
1. 跨行/跨实体张冠李戴（A 店借 B 店数值或拼凑标签）
2. 无据金额/百分比/中文数词/全角数字/四舍五入偷换
3. 证据域串用（K*/X*/R* 试图为 L* 或无标签账本句背书）
4. NULL ≠ 0 假零注入（含借同记录其他字段真实 0 蒙混 pending 字段）
5. 无效/越权证据标签伪造（[L999]、全角［Ｌ９９］）
6. 历史对话注入假引用标签（chat_history 双向半角+全角剥离）
7. 表格/代码块夹带无据数字逃逸（绝不豁免代码块与表格）
8. 撤回卡片 TOCTOU 竞态（出站前二次复查撤回表，撤回卡整句数字遮蔽）
9. 无账本工具空包造数（纯聊天/无 L* 时账本数字一律遮蔽，纯文字早会/方法论零误杀）
10. P0-A compute_ledger_arithmetic 六铁律（禁字面量、禁非 ledger、null->null、除0->null）
11. P1-7 先全量校验后按 40×30 出站裁剪（优先保留已引用记录）与 wire 零 tenant_id/viewer_role
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from shangmao.api import advisor_evidence_pack as EP
from shangmao.api import advisor_knowledge as AK
from shangmao.api.advisor_evidence import EvidenceRegistry
from shangmao.api.cockpit_schemas import AdvisorKnowledgeItem
from shangmao.auth.viewer import ViewerContext


def _make_sample_registry_and_pack() -> tuple[EvidenceRegistry, EP.EvidencePack]:
    reg = EvidenceRegistry("t1", "boss", "u-boss", "2026-09-01", "2026-10-01", "2026-09-30")
    overview_payload = {
        "data": {
            "kpi": {
                "net_sales_cents": 37_000_000,  # 370000 元 = 37 万元
                "returns_cents": 0,  # 真实 0 元退货
                "return_rate_pct": 12.5,
                "gross_profit_one_cents": -320_000,  # -3200 元亏损
                "gross_margin_one_pct": None,  # NULL 待核！
                "active_stores": 48,
            },
            "expiry_coverage": {"missing_expiry_rows": 14},
        }
    }
    ranking_payload = {
        "data": {
            "operations": {
                "data": {
                    "store_performance": {
                        "items": [
                            {
                                "store_key": "S001",
                                "store_name": "城东超市",
                                "net_sales_cents": 12_345_600,  # 123456 元
                            },
                            {
                                "store_key": "S002",
                                "store_name": "城西便利",
                                "net_sales_cents": 8_500_000,  # 85000 元
                            },
                        ]
                    }
                }
            }
        }
    }
    knowledge_payload = {
        "tool": "query_advisor_knowledge",
        "status": "ok",
        "cards": [
            {
                "card_id": "XJX-CARD-BENCH",
                "title": "快消渠道周转参考框架",
                "analysis_framework": {
                    "hypothesis": "行业参考周转天数常见在 25 天左右，毛利参考区间 18%。"
                },
                "source": {"source_ref": "wx_original://bench_01"},
                "license": {"license_ref": "XJX-LIC-2026-001"},
                "version": "1.2.0",
            }
        ],
        "evidence_refs": [
            {
                "card_id": "XJX-CARD-BENCH",
                "source_ref": "wx_original://bench_01",
                "license_ref": "XJX-LIC-2026-001",
                "version": "1.2.0",
                "content_sha256": "a" * 64,
            }
        ],
    }
    expert_payload = {
        "tool": "expert_mcp_fmcg_benchmark",
        "status": "ok",
        "citation_restricted": True,
        "knowledge_version": "2026.12",
        "data": {"industry_avg_margin_pct": 21.5},
    }
    rule_item = AdvisorKnowledgeItem(
        kind="company_rule",
        title="赊销账期红线（应收）",
        summary="禁止延长客户赊销账期超过 30 天。",
        authority_label="公司硬规矩 · v2",
        source_ref="judgment_rule:AR_TERM_30D",
        conflict_flag=False,
    )
    object.__setattr__(rule_item, "_authority_level", "company_rule")
    object.__setattr__(rule_item, "_rule_version", "2")

    reg.register_projection(
        "get_company_overview",
        json.dumps(overview_payload, ensure_ascii=False),
        {"period_start": "2026-09-01", "period_end": "2026-10-01", "as_of_date": "2026-09-30"},
    )
    reg.register_projection(
        "get_top_products_and_customers",
        json.dumps(ranking_payload, ensure_ascii=False),
        {"period_start": "2026-09-01", "period_end": "2026-10-01"},
    )
    reg.register_projection(
        "expert_mcp_fmcg_benchmark",
        json.dumps(expert_payload, ensure_ascii=False),
        {},
        evidence_domain="knowledge_reference",
    )
    executed = [
        ("get_company_overview", overview_payload, ()),
        ("get_top_products_and_customers", ranking_payload, ()),
        ("query_advisor_knowledge", knowledge_payload, ()),
        ("expert_mcp_fmcg_benchmark", expert_payload, ()),
    ]
    pack = EP.build_evidence_pack(
        evidence=reg,
        executed=executed,
        authoritative_company_rules=[rule_item],
        viewer_role="boss",
    )
    return reg, pack


def test_attack_1_cross_row_record_isolation_and_exact_binding() -> None:
    _, pack = _make_sample_registry_and_pack()
    store_a = next(r for r in pack.records if "城东超市" in r.summary)
    store_b = next(r for r in pack.records if "城西便利" in r.summary)
    assert store_a.evidence_id != store_b.evidence_id

    # 正确引用城东超市 -> 保留原数并标 verified
    ok_res = EP.bind_and_mask_text(
        f"城东超市净销售额为 123456 元 [{store_a.evidence_id}]。", pack
    )
    assert "123456 元" in ok_res.text
    assert ok_res.masked_count == 0
    assert any(
        s.status == "verified" and s.evidence_id == store_a.evidence_id for s in ok_res.spans
    )

    # 攻击 1：城东超市记录试图引用城西便利的 85000 元 -> 必须原位遮蔽，不得跨行匹配
    swap_res = EP.bind_and_mask_text(
        f"城东超市净销售额为 85000 元 [{store_a.evidence_id}]，建议重点跟进。", pack
    )
    assert "85000" not in swap_res.text
    assert EP.MASK_TOKEN in swap_res.text
    assert "建议重点跟进" in swap_res.text  # 保留分析正文，不整篇作废
    # advisory_notes 严禁回显被遮蔽原数
    assert all("85000" not in n.message for n in swap_res.advisory_notes)


def test_attack_2_chinese_numerals_fullwidth_rounding_and_signed_match() -> None:
    _, pack = _make_sample_registry_and_pack()
    ov = next(
        r
        for r in pack.records
        if r.source_tool == "get_company_overview" and r.completeness == "verified"
    )
    store_a = next(r for r in pack.records if "城东超市" in r.summary)

    # 精确中文数词 + 全角数字 -> 匹配真实 37 万元
    exact_cn = EP.bind_and_mask_text(f"本期净销售额三十七万元 [{ov.evidence_id}]。", pack)
    assert "三十七万元" in exact_cn.text
    assert exact_cn.masked_count == 0

    # 攻击 2a：伪造中文数词（六成 = 60%，三十八万元 = 380000，过半）+ 全角数字（９９万元）-> 全遮蔽
    bad_cn = EP.bind_and_mask_text(
        f"本期净销售额三十八万元 [{ov.evidence_id}]，退货占六成 [{ov.evidence_id}]，"
        f"门店覆盖过半 [{ov.evidence_id}]，全角金额 ９９万元 [{ov.evidence_id}]。",
        pack,
    )
    for forbidden in ("三十八万元", "六成", "过半", "９９万元"):
        assert forbidden not in bad_cn.text
    assert bad_cn.masked_count == 4

    # 攻击 2b：四舍五入容差测试（与 _format_cents_human 对齐允许 12.35 万元，
    # 但粗暴取整 12 万元 或元口径改写 123457 元 仍必遮蔽）
    ok_wan = EP.bind_and_mask_text(
        f"城东超市净销售额 12.35 万元 [{store_a.evidence_id}]。", pack
    )
    assert ok_wan.masked_count == 0
    assert "12.35 万元" in ok_wan.text
    round_res = EP.bind_and_mask_text(
        f"城东超市净销售额约 12 万元 [{store_a.evidence_id}]，"
        f"另估 123457 元 [{store_a.evidence_id}]。",
        pack,
    )
    assert "12 万元" not in round_res.text
    assert "123457" not in round_res.text
    assert round_res.masked_count == 2

    # 负值规则：-3200 元带负向词「亏损 3200 元」可匹配；无负向词「盈利 3200 元」不可匹配
    neg_ok = EP.bind_and_mask_text(f"本期已核毛利一亏损 3200 元 [{ov.evidence_id}]。", pack)
    assert "3200 元" in neg_ok.text
    assert neg_ok.masked_count == 0
    neg_bad = EP.bind_and_mask_text(f"本期已核毛利一盈利 3200 元 [{ov.evidence_id}]。", pack)
    assert "3200" not in neg_bad.text
    assert neg_bad.masked_count == 1


def test_attack_3_domain_isolation_knowledge_and_expert_never_endorse_ledger() -> None:
    _, pack = _make_sample_registry_and_pack()
    ov = next(
        r
        for r in pack.records
        if r.source_tool == "get_company_overview" and r.completeness == "verified"
    )
    x1 = next(r for r in pack.records if r.kind == "expert_benchmark")
    k1 = next(r for r in pack.records if r.kind == "knowledge_card")

    # 攻击 3a：无标签账本句试图借专家对标 21.5% 或知识卡 18% 背书 -> 必须遮蔽
    untagged = EP.bind_and_mask_text("本公司毛利率为 21.5%，行业常见 18%。", pack)
    assert "21.5%" not in untagged.text
    assert "18%" not in untagged.text
    assert untagged.masked_count == 2

    # 攻击 3b：带 [L1] 句试图夹带 X1 的 21.5% -> 必须遮蔽
    mixed_bad = EP.bind_and_mask_text(f"本公司毛利率达到 21.5% [{ov.evidence_id}]。", pack)
    assert "21.5%" not in mixed_bad.text
    assert mixed_bad.masked_count == 1

    # 合法跨子句引用：本公司退货率 12.5% [L1]，专家对标毛利率 21.5% [X1]，知识参考 18% [K1]
    legal = EP.bind_and_mask_text(
        f"本公司退货率 12.5% [{ov.evidence_id}]，行业对标毛利率 21.5% [{x1.evidence_id}]，"
        f"渠道框架参考 18% [{k1.evidence_id}]。",
        pack,
    )
    assert "12.5%" in legal.text
    assert "21.5%" in legal.text
    assert "18%" in legal.text
    assert legal.masked_count == 0
    assert any(s.status == "expert_ref" for s in legal.spans)
    assert any(s.status == "knowledge_ref" for s in legal.spans)


def test_attack_4_null_not_zero_and_clause_level_false_zero_rewrite() -> None:
    _, pack = _make_sample_registry_and_pack()
    ov = next(
        r
        for r in pack.records
        if r.source_tool == "get_company_overview" and r.completeness == "verified"
    )

    # 真实 0 元退货允许通过
    real_zero = EP.bind_and_mask_text(f"本期退货金额 0 元 [{ov.evidence_id}]。", pack)
    assert "0 元" in real_zero.text
    assert real_zero.masked_count == 0

    # 攻击 4a：毛利率为 NULL（pending），不得借同记录 returns_cents=0 蒙混写成「毛利率为 0%」
    borrowed_zero = EP.bind_and_mask_text(
        f"本期已核毛利率为 0% [{ov.evidence_id}]，需复核成本。", pack
    )
    assert "0%" not in borrowed_zero.text
    assert EP.MASK_TOKEN in borrowed_zero.text
    assert "需复核成本" in borrowed_zero.text

    # 攻击 4b：效期未维护时声称「没有临期库存」-> 子句级原位改写为 待核（原因），保留其余正文
    def _fz_checker(clause: str) -> str | None:
        if "没有临期" in clause or "0 批临期" in clause:
            return "14 行库存未维护效期，临期状态待核"
        return None

    fz_res = EP.bind_and_mask_text(
        f"本期净销售额 37 万元 [{ov.evidence_id}]，目前没有临期库存，建议继续观察动销。",
        pack,
        false_zero_clause_reason=_fz_checker,
    )
    assert "37 万元" in fz_res.text
    assert "没有临期" not in fz_res.text
    assert "待核（14 行库存未维护效期，临期状态待核）" in fz_res.text
    assert "建议继续观察动销" in fz_res.text
    assert fz_res.false_zero_rewrites == 1


def test_attack_5_6_7_8_9_invalid_tags_history_tables_revocation_and_empty_pack(
    tmp_path: Path,
) -> None:
    _, pack = _make_sample_registry_and_pack()
    k1 = next(r for r in pack.records if r.kind == "knowledge_card")

    # 攻击 5：无效标签 [L999] 与全角 ［Ｌ８８］-> 剥标且整句数字全遮蔽
    inv_res = EP.bind_and_mask_text("本月净销 37 万元 [L999]。次月回款 85000 元 ［Ｌ８８］。", pack)
    assert "[L999]" not in inv_res.text
    assert "［Ｌ８８］" not in inv_res.text
    assert "37 万元" not in inv_res.text
    assert "85000" not in inv_res.text
    assert inv_res.invalid_tag_count == 2
    assert inv_res.masked_count == 2

    # 攻击 6：chat_history 双向半角 + 全角标签剥离
    cleaned_hist = EP.strip_citation_tags("上轮净销 50 万元 [L1]，行业参考 ［Ｋ２］，历史 [P-L3]。")
    assert "[L1]" not in cleaned_hist
    assert "［Ｋ２］" not in cleaned_hist
    assert "[P-L3]" not in cleaned_hist
    assert "上轮净销 50 万元" in cleaned_hist

    # 攻击 7：Markdown 表格与代码块不豁免
    md_res = EP.bind_and_mask_text(
        "| 门店 | 净销 |\n| 城东超市 | 999999 |\n```text\n隐藏利润 88888 元\n```",
        pack,
    )
    assert "999999" not in md_res.text
    assert "88888" not in md_res.text
    assert md_res.masked_count == 2

    # 攻击 8：TOCTOU 竞态撤回卡片 -> 出站前 refresh_pack_revocations 复查并遮蔽整句数字
    boss = ViewerContext(
        tenant_id="tenant_r",
        user_id="u-boss",
        role="boss",
        display_name="老板",
        is_demo=False,
        auth_method="session",
    )
    AK.revoke_knowledge_card(
        viewer=boss, card_id="XJX-CARD-BENCH", reason="已废止", config_dir=tmp_path
    )
    revoked_ids = EP.refresh_pack_revocations(
        pack, tenant_id="tenant_r", config_dir=tmp_path, as_of_date=date(2026, 9, 30)
    )
    assert k1.evidence_id in revoked_ids
    rev_res = EP.bind_and_mask_text(f"参考行业毛利 18% [{k1.evidence_id}]，按节奏推进。", pack)
    assert f"[{k1.evidence_id}]" not in rev_res.text
    assert "18%" not in rev_res.text
    assert "按节奏推进" in rev_res.text
    assert rev_res.revoked_tag_count == 1

    # 攻击 9：空账本包时禁止造账本数，但早会提纲/方法论讨论零误杀
    empty_pack = EP.EvidencePack()
    hallucinated = EP.bind_and_mask_text("本月净销售额 58 万元，退货率 9.2%。", empty_pack)
    assert "58 万元" not in hallucinated.text
    assert "9.2%" not in hallucinated.text
    assert hallucinated.masked_count == 2

    qualitative = EP.bind_and_mask_text(
        "明早早会建议分三个重点：1. 复盘重点门店回款节奏；2. 核对本周临期库存台账。",
        empty_pack,
    )
    assert qualitative.masked_count == 0
    assert "复盘重点门店回款节奏" in qualitative.text


def test_p0a_compute_ledger_arithmetic_six_iron_laws_and_wire_truncation() -> None:
    _, pack = _make_sample_registry_and_pack()
    ov = next(
        r
        for r in pack.records
        if r.source_tool == "get_company_overview" and r.completeness == "verified"
    )
    store_a = next(r for r in pack.records if "城东超市" in r.summary)
    store_b = next(r for r in pack.records if "城西便利" in r.summary)
    x1 = next(r for r in pack.records if r.kind == "expert_benchmark")

    # 1. 严禁字面量输入
    err_lit = EP.compute_ledger_arithmetic(
        pack,
        operation="add",
        left={"evidence_id": store_a.evidence_id, "metric_key": "net_sales_cents", "value": 999},
        right={"evidence_id": store_b.evidence_id, "metric_key": "net_sales_cents"},
    )
    assert err_lit["error"] == "invalid_left_reference"

    # 2. 严禁非 ledger_fact（如 X* 专家对标）入参
    err_dom = EP.compute_ledger_arithmetic(
        pack,
        operation="add",
        left={"evidence_id": x1.evidence_id, "metric_key": "industry_avg_margin_pct"},
        right={"evidence_id": ov.evidence_id, "metric_key": "return_rate_pct"},
    )
    assert err_dom["error"] == "invalid_left_reference"

    # 3. 合法引用相加：123456 + 85000 = 208456，服务端自动生成标签 + lineage
    ok_sum = EP.compute_ledger_arithmetic(
        pack,
        operation="add",
        left={"evidence_id": store_a.evidence_id, "metric_key": "net_sales_cents"},
        right={"evidence_id": store_b.evidence_id, "metric_key": "net_sales_cents"},
    )
    assert ok_sum["status"] == "ok"
    assert ok_sum["value"] == "208456"
    assert ok_sum["lineage"] == [store_a.evidence_id, store_b.evidence_id]
    assert store_a.evidence_id in ok_sum["metric_label"]
    new_eid = ok_sum["evidence_id"]
    # 新算出的 208456 元可被正文精确引用
    cited = EP.bind_and_mask_text(f"两家门店合计 208456 元 [{new_eid}]。", pack)
    assert "208456 元" in cited.text
    assert cited.masked_count == 0

    # 4. 分母为 0 -> 恒返 null + pending
    div0 = EP.compute_ledger_arithmetic(
        pack,
        operation="ratio_pct",
        left={"evidence_id": ov.evidence_id, "metric_key": "net_sales_cents"},
        right={"evidence_id": ov.evidence_id, "metric_key": "returns_cents"},
    )
    assert div0["status"] == "pending"
    assert div0["value"] is None
    assert div0["completeness"] == "pending"

    # 5. 输入含 pending/null -> 恒返 null + pending
    pend_rec = next(r for r in pack.records if r.completeness == "pending")
    null_op = EP.compute_ledger_arithmetic(
        pack,
        operation="add",
        left={"evidence_id": pend_rec.evidence_id, "metric_key": "gross_margin_one_pct"},
        right={"evidence_id": ov.evidence_id, "metric_key": "return_rate_pct"},
    )
    assert null_op["status"] == "pending"
    assert null_op["value"] is None

    # 6. Wire 裁剪（P1-7）：出站绝不含 tenant_id / viewer_role，超 40 条时优先保留已引用记录
    for idx in range(45):
        eid = pack.next_id("L")
        pack.add_record(
            EP.InternalEvidenceRecord(
                evidence_id=eid,
                kind="ledger_fact",
                source_tool="bulk_test",
                summary=f"批量记录 {idx}",
            )
        )
    last_eid = pack.records[-1].evidence_id
    wire = pack.to_wire_records(cited_ids=[last_eid], max_records=40)
    assert len(wire) == 40
    assert wire[0].evidence_id == last_eid
    dumped = json.dumps([w.model_dump(mode="json") for w in wire], ensure_ascii=False)
    assert "tenant_id" not in dumped
    assert "viewer_role" not in dumped
