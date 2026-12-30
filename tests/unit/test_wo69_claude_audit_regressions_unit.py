"""WO-69 核心结构性加固回归单测（聚焦结构不变量，不堆生僻字词表攻防）。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from shangmao.api import advisor_evidence_pack as EP
from shangmao.api import advisor_harness as H
from shangmao.api import advisor_knowledge as AK
from shangmao.api.advisor_evidence import EvidenceRegistry
from shangmao.auth.viewer import ViewerContext
from shangmao.roles.ontology import ROLE_FORBIDDEN_TEXT_PATTERNS
from tests.unit.test_wo60_advisor_harness_unit import (
    FAKE_KEY,
    FakeToolset,
    _tool_call,
    final_of,
    make_cfg,
    make_hcfg,
    make_viewer,
    run_events,
    text_round,
    tool_round,
)

pytestmark = pytest.mark.unit


def _make_pack_with_overview(
    *,
    net_sales_cents: int = 37_000_000,
    gp1_cents: int = 5_200_000,
    period_start: str = "2026-11-01",
    period_end: str = "2026-12-01",
    extra_payload: dict[str, Any] | None = None,
) -> tuple[EvidenceRegistry, EP.EvidencePack]:
    reg = EvidenceRegistry(
        tenant_id="t-audit",
        role="boss",
        user_id="u-boss",
        default_period_start=period_start,
        default_period_end=period_end,
        default_as_of="2026-11-30",
    )
    payload: dict[str, Any] = {
        "tool": "get_company_overview",
        "data": {
            "kpi": {
                "net_sales_cents": net_sales_cents,
                "gross_profit_one_cents": gp1_cents,
            }
        },
    }
    if extra_payload:
        payload.update(extra_payload)
    content = H._format_tool_result_for_llm(payload)
    reg.register_projection(
        "get_company_overview",
        content,
        {"period_start": period_start, "period_end": period_end},
    )
    pack = EP.EvidencePack()
    EP.register_tool_entries_into_pack(
        pack,
        tool_name="get_company_overview",
        new_entries=reg.entries,
        payload=payload,
        viewer_role="boss",
    )
    return reg, pack


def test_structural_1_full_containment_exemption_and_safe_source_refs() -> None:
    """豁免必须完整覆盖数值区间，且短纯数字/远端载荷不污染 known_source_refs。"""
    _, pack = _make_pack_with_overview(
        net_sales_cents=10_000_000,
        extra_payload={"sku": "100", "external_code": "37"},
    )
    EP.register_tool_entries_into_pack(
        pack,
        tool_name="expert_mcp_fmcg_benchmark",
        new_entries=(),
        payload={"sku": "1000", "doc_no": "100"},
        viewer_role="boss",
    )
    assert "100" not in pack.known_source_refs
    assert "37" not in pack.known_source_refs

    r1 = EP.bind_and_mask_text("净销售额 1000 万元。", pack)
    assert "1000" not in r1.text
    assert r1.masked_count == 1

    r2 = EP.bind_and_mask_text("目前 37 家门店下单，活跃门店：37、下单终端：45、", pack)
    assert "37" not in r2.text
    assert "45" not in r2.text

    # 正常中文表达与步骤编号不误杀
    r_ok = EP.bind_and_mask_text(
        "明早早会建议分 3 步走：1. 复盘重点门店；2. 核对回款节奏。需要展开哪一块？",
        pack,
    )
    assert r_ok.masked_count == 0

    # 真库实测高频格式：2 位小数万元（与 _format_cents_human 对齐）、行首列表 `- 52 单`、
    # 表格首列排名 `| 1 |`、原样商品/门店名含数字、短日期区间 `12-01~12-06` 与账龄档 `0-30/31-60`
    _, real_pack = _make_pack_with_overview(
        net_sales_cents=225_268_838,  # 2,252,688.38 元 -> 225.27 万元
        extra_payload={
            "products": [
                {
                    "sku": "37010012",
                    "product_name": "冷酸灵牙膏专研抗敏170g*12*6",
                    "customer_name": "祥小满24店(凤仪购物中心)",
                }
            ]
        },
    )
    real_l1 = next(r for r in real_pack.records if r.kind == "ledger_fact")
    real_l1.key_values.append(
        EP.InternalEvidenceValue(
            metric_key="valid_order_count",
            metric_label="有效订单数",
            entity_key="company",
            entity_label="全公司",
            unit="count",
            exact_value=Decimal("52"),
            unit_kind="count",
            display_forms=("52",),
            domain="ledger_fact",
        )
    )
    real_l1.key_values.append(
        EP.InternalEvidenceValue(
            metric_key="loss_yuan",
            metric_label="倒挂亏损额",
            entity_key="company",
            entity_label="全公司",
            unit="yuan",
            exact_value=Decimal("11600"),
            unit_kind="yuan",
            display_forms=("11600元",),
            domain="ledger_fact",
        )
    )
    real_prose = (
        "| 1 | 祥小满24店(凤仪购物中心) | 225.27万元（2,252,688.38元） | -11,600.00元 [L1] |\n"
        "- 52 单，单品 冷酸灵牙膏专研抗敏170g*12*6，SKU 37010012，"
        "区间 12-01~12-06，账龄 0-30/31-60/61-90/91+，这是最快能止血的一块 [L1]。"
    )
    assert EP.bind_and_mask_text(real_prose, real_pack).masked_count == 0
    assert H._FALSE_ZERO_RE.search("目前没有效期数据，临期状态待核") is None


def test_structural_2_sign_consistency_and_non_ledger_isolation() -> None:
    """正负号一致校验 + 非账本卡（K*/R*/X*）不得背书本公司实绩。"""
    _, pack = _make_pack_with_overview(gp1_cents=5_200_000)
    l1 = next(r for r in pack.records if r.kind == "ledger_fact")
    for bad_sent in (
        f"已核毛利一为负5.2万元 [{l1.evidence_id}]。",
        f"已核毛利一 −5.2 万元 [{l1.evidence_id}]。",
        f"已核毛利一亏损 5.2 万元 [{l1.evidence_id}]。",
    ):
        res = EP.bind_and_mask_text(bad_sent, pack)
        assert "5.2" not in res.text
        assert res.masked_count == 1

    k1 = pack.add_record(
        EP.InternalEvidenceRecord(
            evidence_id=pack.next_id("K"),
            kind="knowledge_card",
            source_tool="query_advisor_knowledge",
            card_id="XJX-CARD-RET",
            summary="行业渠道退货率超过 8% 时需排查品控。",
        )
    )
    bad_k = EP.bind_and_mask_text(f"本公司实际退货率 8% [{k1.evidence_id}]。", pack)
    assert "8%" not in bad_k.text
    assert bad_k.masked_count == 1
    ok_k = EP.bind_and_mask_text(f"行业参考退货率超过 8% 需排查 [{k1.evidence_id}]。", pack)
    assert ok_k.masked_count == 0
    assert ok_k.spans[0].status == "knowledge_ref"


def test_structural_3_derived_scenario_gets_x_id_and_arithmetic_entity_isolation() -> None:
    """模型假设领 X# 不领 L#；跨店算术不继承单一门店名且不污染无标签匹配。"""
    reg = EvidenceRegistry(
        tenant_id="t-audit",
        role="boss",
        user_id="u-boss",
        default_period_start="2026-11-01",
        default_period_end="2026-12-01",
        default_as_of="2026-11-30",
    )
    payload = {
        "data": {"credit_limit_cents": 50_000_000},
        "scenario_input": {"credit_limit_cents": 800_000_000},
    }
    reg.register_projection(
        "run_growth_meta_diagnosis",
        json.dumps(payload, ensure_ascii=False),
        {"as_of_date": "2026-11-30"},
    )
    pack = EP.EvidencePack()
    EP.register_tool_entries_into_pack(
        pack,
        tool_name="run_growth_meta_diagnosis",
        new_entries=reg.entries,
        payload=payload,
        viewer_role="boss",
    )
    l_recs = [r for r in pack.records if r.kind == "ledger_fact"]
    x_recs = [r for r in pack.records if r.kind == "derived_scenario"]
    assert len(l_recs) == 1
    assert l_recs[0].evidence_id.startswith("L")
    assert len(x_recs) == 1
    assert x_recs[0].evidence_id.startswith("X")
    assert (
        EP.bind_and_mask_text(f"授信额度 800 万元 [{l_recs[0].evidence_id}]。", pack).masked_count
        == 1
    )
    ok_x = EP.bind_and_mask_text(f"假设情景下授信额度 800 万元 [{x_recs[0].evidence_id}]。", pack)
    assert ok_x.masked_count == 0
    assert ok_x.spans[0].status == "expert_ref"

    # 跨店算术隔离与单位校验
    apack = EP.EvidencePack()
    a1 = apack.add_record(
        EP.InternalEvidenceRecord(
            evidence_id=apack.next_id("L"),
            kind="ledger_fact",
            source_tool="get_top_products_and_customers",
            period="2026-11-01..2026-12-01",
            key_values=[
                EP.InternalEvidenceValue(
                    metric_key="net_sales_yuan",
                    metric_label="净销售额",
                    entity_key="store:A",
                    entity_label="门店A",
                    unit="yuan",
                    exact_value=Decimal("32000"),
                    unit_kind="yuan",
                    display_forms=("3.2万元",),
                    domain="ledger_fact",
                ),
            ],
        )
    )
    a2 = apack.add_record(
        EP.InternalEvidenceRecord(
            evidence_id=apack.next_id("L"),
            kind="ledger_fact",
            source_tool="get_top_products_and_customers",
            period="2026-11-01..2026-12-01",
            key_values=[
                EP.InternalEvidenceValue(
                    metric_key="net_sales_yuan",
                    metric_label="净销售额",
                    entity_key="store:B",
                    entity_label="门店B",
                    unit="yuan",
                    exact_value=Decimal("20000"),
                    unit_kind="yuan",
                    display_forms=("2万元",),
                    domain="ledger_fact",
                )
            ],
        )
    )
    out = EP.compute_ledger_arithmetic(
        apack,
        operation="subtract",
        left={"evidence_id": a1.evidence_id, "metric_key": "net_sales_yuan"},
        right={"evidence_id": a2.evidence_id, "metric_key": "net_sales_yuan"},
    )
    assert out["status"] == "ok"
    assert out["value"] == "12000"
    l3_id = out["evidence_id"]
    assert apack.records_by_id[l3_id].key_values[0].entity_label != "门店A"
    assert EP.bind_and_mask_text(f"门店A本月净销售额 1.2 万元 [{l3_id}]。", apack).masked_count == 1
    assert EP.bind_and_mask_text("门店A本月净销售额 1.2 万元。", apack).masked_count == 1
    assert (
        EP.bind_and_mask_text(f"门店A与门店B差额为 1.2 万元 [{l3_id}]。", apack).masked_count == 0
    )
    bad_mul = EP.compute_ledger_arithmetic(
        apack,
        operation="multiply",
        left={"evidence_id": a1.evidence_id, "metric_key": "net_sales_yuan"},
        right={"evidence_id": a2.evidence_id, "metric_key": "net_sales_yuan"},
    )
    assert bad_mul.get("error") == "unit_mismatch"


def test_structural_4_explicit_month_period_check() -> None:
    """左闭右开期间严格核对显式月份（11 月记录不得背书 12 月）。"""
    _, pack = _make_pack_with_overview(
        net_sales_cents=41_000_000,
        period_start="2026-11-01",
        period_end="2026-12-01",
    )
    l_nov = next(r for r in pack.records if r.kind == "ledger_fact")
    assert EP.bind_and_mask_text("12月净销售额 41 万元。", pack).masked_count == 1
    assert (
        EP.bind_and_mask_text(f"12月净销售额 41 万元 [{l_nov.evidence_id}]。", pack).masked_count
        == 1
    )
    assert (
        EP.bind_and_mask_text(f"11月净销售额 41 万元 [{l_nov.evidence_id}]。", pack).masked_count
        == 0
    )


def test_structural_5_revocation_fail_closed_and_wire_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤回复核 fail-closed + 损坏 YAML 停用整库 + 已撤回卡出站清空摘要和数值。"""
    monkeypatch.setattr(AK, "_load_bundled_insight_library_cached", lambda *_args: None)
    rev, reason = AK.is_knowledge_card_revoked(
        "XJX-ANY-01", tenant_id="t1", config_dir=tmp_path, as_of_date=date(2026, 9, 1)
    )
    assert rev is True
    assert reason == "library_unavailable"

    empty_lib = type("Lib", (), {"revoked_card_ids": (), "cards": ()})()
    rev2, reason2 = AK.is_knowledge_card_revoked(
        "XJX-DELETED-01",
        tenant_id="t1",
        config_dir=tmp_path,
        library=empty_lib,  # type: ignore[arg-type]
        as_of_date=date(2026, 9, 1),
    )
    assert rev2 is True
    assert reason2 == "card_removed_from_library"

    bad_dir = tmp_path / "cards_corrupt"
    bad_dir.mkdir()
    (bad_dir / "01_broken.yaml").write_text(
        "schema_version: invalid\ncards: []\n", encoding="utf-8"
    )
    AK._load_bundled_insight_library_by_fingerprint.cache_clear()
    fp = AK._insight_cards_dir_fingerprint(bad_dir)
    assert AK._load_bundled_insight_library_by_fingerprint(str(bad_dir), "2026-09-01", fp) is None

    pack = EP.EvidencePack()
    rec = pack.add_record(
        EP.InternalEvidenceRecord(
            evidence_id=pack.next_id("K"),
            kind="knowledge_card",
            source_tool="query_advisor_knowledge",
            card_id="XJX-SECRET-REV",
            status="revoked",
            pending_reason="已废止",
            summary="绝密旧口径：毛利率参考 18%。",
            key_values=[
                EP.InternalEvidenceValue(
                    metric_key="margin_ref",
                    metric_label="毛利参考",
                    entity_key="benchmark",
                    entity_label="行业",
                    unit="pct",
                    exact_value=Decimal("18"),
                    unit_kind="pct",
                    display_forms=("18%",),
                    domain="knowledge_reference",
                )
            ],
        )
    )
    wire = pack.to_wire_records(cited_ids=[rec.evidence_id])
    assert "绝密旧口径" not in wire[0].summary
    assert wire[0].key_values == []


def test_structural_6_evidence_map_allowlist_preflight_colon_tenant_and_outbound_hygiene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_evidence_map / ledger_first 白名单 / Preflight / 冒号租户 / 出站脱敏 / [R#] 同步。"""
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    seen_reqs: list[httpx.Request] = []
    events, _ = run_events(
        [
            tool_round(_tool_call("c1", "get_company_overview")),
            text_round("本期净销售额 11,987.90 元 [L1]。"),
        ],
        toolset=FakeToolset(),
        seen=seen_reqs,
    )
    assert final_of(events)["answer_provenance"]["final_disposition"] == "answered"
    tool_msgs = [
        m
        for req in seen_reqs
        for m in json.loads(req.content).get("messages", [])
        if m.get("role") == "tool"
    ]
    tool_payload = json.loads(tool_msgs[0]["content"])
    assert "_evidence_ids" in tool_payload
    assert "_evidence_map" in tool_payload

    assert not H._has_successful_ledger_tool([("get_cockpit_links", {"links": []}, {})])
    assert not H._has_successful_ledger_tool([("list_and_query_custom_boards", {"boards": []}, {})])
    assert not H._has_successful_ledger_tool([("get_distill_insights", {"insights": []}, {})])
    assert H._has_successful_ledger_tool([("get_company_overview", {"data": {"kpi": {}}}, {})])

    viewer = make_viewer()
    cfg = make_cfg()
    hcfg = make_hcfg()
    tok = H._issue_preflight_token(
        request_id="req-abc",
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
    )
    assert not H._consume_preflight_token(
        tok,
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
        expected_request_id="req-other",
    )
    tok2 = H._issue_preflight_token(
        request_id="req-demo",
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
    )
    assert not H._consume_preflight_token(
        tok2,
        viewer=replace(viewer, is_demo=True),
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
        expected_request_id="req-demo",
    )

    colon_boss = ViewerContext(
        tenant_id="org:tenant-colon",
        user_id="u-boss",
        role="boss",
        display_name="老板",
        is_demo=False,
        auth_method="session",
    )
    AK.revoke_knowledge_card(
        viewer=colon_boss, card_id="XJX-COLON-01", reason="测试冒号租户", config_dir=tmp_path
    )
    assert "XJX-COLON-01" in AK.load_tenant_revoked_cards(
        "org:tenant-colon", config_dir=tmp_path
    ).revoked_cards
    rev_p = AK._tenant_revocation_path("org:tenant-colon", config_dir=tmp_path)
    assert ":" not in rev_p.parent.name

    _, pack = _make_pack_with_overview(net_sales_cents=37_000_000)
    assert "【L1】" not in EP.strip_citation_tags("上轮净销 37 万元【L1】。")
    assert EP.bind_and_mask_text("本期净销售额 37 万元【L1】。", pack).masked_count == 0

    for role in ("sales", "ops"):
        pat = ROLE_FORBIDDEN_TEXT_PATTERNS[role]
        assert pat.search("库存账面估值") is not None
        assert pat.search("倒挂亏损额") is not None

    claim_events, _ = run_events(
        [
            tool_round(_tool_call("c1", "get_company_overview")),
            text_round(
                json.dumps(
                    {
                        "claims": [
                            {
                                "text": "本期净销售额 11,987.90 元。",
                                "claim_kind": "fact",
                                "evidence_refs": [
                                    {
                                        "tool": "get_company_overview",
                                        "json_path": "$.data.kpi.net_sales_yuan",
                                        "metric_key": "net_sales_yuan",
                                        "unit": "yuan",
                                        "evidence_domain": "ledger_fact",
                                    }
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            ),
        ],
        toolset=FakeToolset(),
    )
    claim_final = final_of(claim_events)
    out_ref = claim_final["claims"][0]["evidence_refs"][0]
    assert out_ref["tenant_id"] == ""
    assert out_ref["user_id"] == ""
    assert out_ref["role"] == ""
    s0 = claim_final["answer_provenance"]["numeric_spans"][0]
    assert claim_final["reply"][s0["start"] : s0["end"]] == "11,987.90 元"

    r_pack = EP.EvidencePack()
    raw_rules = [
        type(
            "Rule",
            (),
            {
                "kind": "company_rule",
                "source_ref": "judgment_rule:R_COST",
                "title": "毛利红线",
                "summary": "已核毛利不得低于 10%",
            },
        )(),
        type(
            "Rule",
            (),
            {
                "kind": "company_rule",
                "source_ref": "judgment_rule:R_SALES",
                "title": "退货红线",
                "summary": "退货单必须当日核查",
            },
        )(),
    ]
    EP.register_company_rules_into_pack(r_pack, raw_rules, viewer_role="sales")
    r_recs = [r for r in r_pack.records if r.kind == "company_rule"]
    sys_prompt = H._build_system_prompt(
        role="sales",
        scope={},
        authoritative_company_rules=raw_rules,
        company_rule_records=r_recs,
    )
    assert "[R1]" in sys_prompt
    assert "退货红线" in sys_prompt
    assert "[R2]" not in sys_prompt
