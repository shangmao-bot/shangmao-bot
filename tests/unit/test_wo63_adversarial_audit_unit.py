"""WO-63 Kimi 工作质量对抗性审计回归单测（覆盖 12 项 P0 与 7 项 P1 真实缺陷）。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from shangmao.api import (
    advisor_evidence as E,
)
from shangmao.api import (
    advisor_harness as H,
)
from shangmao.api import (
    advisor_knowledge as K,
)
from shangmao.api import (
    expert_membership_mcp as M,
)
from shangmao.api import (
    output_verifier as OV,
)
from shangmao.api.cloud_advisor import CloudAdvisorError
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorClaim
from shangmao.money import scenario_yuan_to_cents
from tests.unit.test_wo60_advisor_harness_unit import text_round
from tests.unit.test_wo63_expert_unit import _membership
from tests.unit.test_wo63_final_review_unit import _activate, _cfg, _signed_ticket
from tests.unit.test_wo63_original_questions_unit import (
    FakeToolset,
    _claims,
    _fact,
    final_of,
    run_events,
    tool_round,
)
from tests.unit.test_wo63_provenance_unit import _expert_turn, _run_node_provenance

_SCOPE = {
    "period_start": "2026-12-01",
    "period_end": "2026-12-19",
    "as_of_date": "2026-12-18",
}
pytestmark = pytest.mark.unit
pytest_plugins = ("tests.unit.test_wo63_knowledge_membership_unit",)


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: "sk-test-key")
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_HARNESS_USE_QUERY_PLAN", "1")


def _pack_from_registry(
    reg: E.EvidenceRegistry,
    *,
    baseline_periods: frozenset[tuple[str, str]] = frozenset(),
) -> H.EvidencePack:
    pack = H.EvidencePack()
    by_tool: dict[str, list[Any]] = {}
    for entry in reg.entries:
        by_tool.setdefault(entry.tool, []).append(entry)
    for tname, entries in by_tool.items():
        H.register_tool_entries_into_pack(
            pack,
            tool_name=tname,
            new_entries=entries,
            payload={},
            baseline_periods=baseline_periods,
        )
    return pack


def _boss_viewer(tenant_id: str = "t-adv") -> ViewerContext:
    return ViewerContext(
        user_id="u-boss",
        username="boss",
        display_name="老板",
        role="boss",
        tenant_id=tenant_id,
        is_demo=False,
        auth_method="session",
    )


def _sales_viewer(tenant_id: str = "t-adv") -> ViewerContext:
    return ViewerContext(
        user_id="u-sales",
        username="sales1",
        display_name="业务员",
        role="sales",
        tenant_id=tenant_id,
        is_demo=False,
        auth_method="session",
    )


def test_adv_b_p0_1_and_4_real_tool_envelopes_and_extreme_negative_margin(
    tmp_path: Path,
) -> None:
    """真实 TabEnvelope(meta) 与扁平 working_capital 信封回填专家参数，保留 -1294.2% 负毛利。"""
    overview_payload = {
        "tool": "get_company_overview",
        "tenant_id": "t-adv",
        "role": "boss",
        "meta": {
            "period_start": "2026-12-01",
            "period_end": "2026-12-19",
            "as_of_date": "2026-12-18",
            "dim_key": None,
            "dim_node": None,
        },
        "data": {
            "kpi": {
                "gross_sales_cents": 1_000_000,
                "returns_cents": 1_200_000,
                "net_sales_cents": -200_000,
                "return_rate_pct": 120.0,
                "return_coverage_status": "complete",
                "gross_profit_one_cents": -12_942_000,
                "gross_margin_one_pct": -1294.2,
                "cost_coverage_pct": 100.0,
                "cost_coverage_status": "complete",
            }
        },
    }
    wc_flat_payload = {
        "tool": "get_working_capital_and_aging",
        "tenant_id": "t-adv",
        "role": "boss",
        "as_of_date": "2026-12-18",
        "active_unit_dim": "store",
        "working_capital": {
            "working_capital_cents": 5_000_000,
            "ar_net_balance_cents": 2_400_000,
        },
        "ar_aging": {
            "balance_status": "complete",
            "ar_net_balance_cents": 2_400_000,
        },
    }
    returns_payload = {
        "tool": "get_returns_analysis",
        "tenant_id": "t-adv",
        "role": "boss",
        "data": {
            "period": {
                "period_start": "2026-12-01",
                "period_end": "2026-12-19",
                "as_of_date": "2026-12-18",
            },
            "scope": {"dim_node": None, "attribution_status": "complete"},
            "summary": {
                "gross_sales_cents": 1_000_000,
                "returns_cents": 1_200_000,
                "net_sales_cents": -200_000,
                "return_rate_pct": 120.0,
                "return_coverage_status": "complete",
            },
            "top_return_customers": [
                {"customer_name": "桥西超市", "returns_cents": 600_000, "return_share_pct": 50.0}
            ],
        },
    }
    pnl_payload = {
        "tool": "get_profit_and_loss_ranking",
        "tenant_id": "t-adv",
        "role": "boss",
        "data": {
            "period": {
                "period_start": "2026-12-01",
                "period_end": "2026-12-19",
                "as_of_date": "2026-12-18",
            },
            "scope": {"dim_node": None, "attribution_status": "complete"},
            "summary": {
                "cost_coverage_status": "complete",
                "gross_margin_one_pct": -1294.2,
                "loss_making_sku_count": 166,
            },
            "population_summary": {
                "entity_dim": "sku",
                "total_active_entities": 420,
                "loss_making_count": 166,
            },
        },
    }
    executed = [
        ("get_company_overview", overview_payload, dict(_SCOPE)),
        ("get_working_capital_and_aging", wc_flat_payload, {"as_of_date": "2026-12-18"}),
        ("get_returns_analysis", returns_payload, dict(_SCOPE)),
        ("get_profit_and_loss_ranking", pnl_payload, {**_SCOPE, "entity_dim": "sku"}),
    ]
    resolved = M.resolve_expert_mcp_arguments(
        "expert_mcp_channel_diagnosis",
        {"issue_scenario": "negative_gross_margin"},
        executed,
        tenant_id="t-adv",
        role="boss",
        scope=_SCOPE,
    )
    assert resolved["gross_margin_pct"] == -1294.2
    assert resolved["return_rate_pct"] == 120.0
    assert resolved["top1_return_share_pct"] == 50.0
    assert resolved["ar_to_monthly_sales_ratio"] is None

    # 完整自然月且净销为正时，扁平 working_capital 信封可正常算出应收占月销比
    full_month = {
        "period_start": "2026-12-01",
        "period_end": "2027-01-01",
        "as_of_date": "2026-12-31",
    }
    pos_overview = json.loads(json.dumps(overview_payload))
    pos_overview["meta"].update(full_month)
    pos_overview["data"]["kpi"]["net_sales_cents"] = 800_000
    pos_overview["data"]["kpi"]["returns_cents"] = 200_000
    pos_overview["data"]["kpi"]["return_rate_pct"] = 20.0
    pos_wc = json.loads(json.dumps(wc_flat_payload))
    pos_wc["as_of_date"] = "2026-12-31"
    pos_returns = json.loads(json.dumps(returns_payload))
    pos_returns["data"]["period"].update(full_month)
    pos_returns["data"]["summary"]["net_sales_cents"] = 800_000
    pos_returns["data"]["summary"]["returns_cents"] = 200_000
    pos_returns["data"]["summary"]["return_rate_pct"] = 20.0
    resolved_pos = M.resolve_expert_mcp_arguments(
        "expert_mcp_channel_diagnosis",
        {"issue_scenario": "ar_overdue_pressure"},
        [
            ("get_company_overview", pos_overview, dict(full_month)),
            ("get_working_capital_and_aging", pos_wc, {"as_of_date": "2026-12-31"}),
            ("get_returns_analysis", pos_returns, dict(full_month)),
        ],
        tenant_id="t-adv",
        role="boss",
        scope=full_month,
    )
    assert resolved_pos["ar_to_monthly_sales_ratio"] == 3.0
    assert resolved_pos["gross_margin_pct"] == -1294.2

    # sanitize 与本地专家算子不得将 -1294.2% 静默抹成 None 并谎报“未见极端单点失血”
    sanitized = M.sanitize_expert_mcp_arguments("expert_mcp_channel_diagnosis", resolved)
    assert sanitized["gross_margin_pct"] == -1294.2
    local_diag = M.execute_expert_membership_mcp_tool(
        viewer=_boss_viewer(),
        membership=_membership(),
        tool_name="expert_mcp_channel_diagnosis",
        raw_args=resolved,
        config_dir=tmp_path,
    )
    findings_blob = json.dumps(local_diag, ensure_ascii=False)
    assert "-1294.2%" in findings_blob
    assert "未见极端单点失血" not in findings_blob

    # 显式传入历史 period_start/period_end 时，必须清除粘滞的当期 scope.as_of_date
    hist_overview = json.loads(json.dumps(pos_overview))
    hist_overview["meta"]["period_start"] = "2026-11-01"
    hist_overview["meta"]["period_end"] = "2026-12-01"
    hist_overview["meta"]["as_of_date"] = "2026-11-30"
    resolved_hist = M.resolve_expert_mcp_arguments(
        "expert_mcp_channel_diagnosis",
        {
            "issue_scenario": "high_return_rate",
            "period_start": "2026-11-01",
            "period_end": "2026-12-01",
        },
        [
            (
                "get_company_overview",
                hist_overview,
                {"period_start": "2026-11-01", "period_end": "2026-12-01"},
            )
        ],
        tenant_id="t-adv",
        role="boss",
        scope=_SCOPE,
    )
    assert resolved_hist["return_rate_pct"] == 20.0


def test_adv_b_p0_2_untrusted_verify_host_malleability_and_downgrade_blocked(
    tmp_path: Path,
    signing_key: Ed25519PrivateKey,
) -> None:
    """非签名订阅码拒绝不可信远端主机、签名票拒绝非规范填充篡改、续期禁止缩短有效期。"""
    cfg = replace(
        _cfg(instance_id="inst-a"),
        activated_at="",
        cloud_base_url="https://api.xinjingxiao.com",
    )
    called = False

    def _forbid_network(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(
            200, json={"subscription_id": "sub-evil-001", "expires_at": "2099-01-01"}
        )

    evil_client = httpx.Client(transport=httpx.MockTransport(_forbid_network))
    with pytest.raises(CloudAdvisorError) as exc_info:
        M.activate_or_renew_expert_membership(
            tenant_id="t-adv",
            actor_user_id="u-boss",
            subscription_code="PLAIN-CODE-2026-ABCD",
            mcp_base_url="https://evil-verifier.example.org",
            consent_accepted=True,
            config_dir=tmp_path,
            http_client=evil_client,
            cfg=cfg,
            require_trusted_verify_host=True,
        )
    assert exc_info.value.code == "untrusted_membership_host"
    assert exc_info.value.status_code == 403
    assert called is False

    # 已激活订阅续期不得缩短有效期（无论原订阅是签名票还是远端白名单）
    now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    long_ticket = _signed_ticket(
        signing_key,
        subscription_id="sub-long-20271231",
        expires_at="2027-12-31T23:59:59+08:00",
    )
    first_view = _activate(long_ticket, tmp_path, cfg=cfg)
    assert first_view.status == "active"

    # 往签名段末尾追加 "=" 填充变形应被严格拒绝，不得绕过幂等指纹
    with pytest.raises(CloudAdvisorError) as pad_err:
        M.activate_or_renew_expert_membership(
            tenant_id="tenant-final-review",
            actor_user_id="u-boss",
            subscription_code=long_ticket + "=",
            mcp_base_url="https://mcp.xinjingxiao.example",
            consent_accepted=True,
            config_dir=tmp_path,
            cfg=cfg,
            now_dt=now_dt,
        )
    assert pad_err.value.code == "invalid_subscription_code"

    short_ticket = _signed_ticket(
        signing_key,
        subscription_id="sub-short-20270301",
        expires_at="2027-03-01T23:59:59+08:00",
    )
    with pytest.raises(CloudAdvisorError) as short_err:
        _activate(short_ticket, tmp_path, cfg=cfg)
    assert short_err.value.code == "invalid_subscription_code"


def test_adv_b_p0_3_real_bundled_knowledge_cards_work_on_historical_as_of_date() -> None:
    """真实内置 YAML 知识卡在历史账本截止日及默认 general 主题下正常返回。"""
    res_general = K.query_advisor_knowledge(
        viewer=_boss_viewer(),
        topic="general",
        industry="fmcg",
        scope="company",
        as_of_date=date(2026, 6, 15),
    )
    assert res_general["status"] == "ok"
    assert len(res_general["cards"]) >= 1

    res_wf = K.query_advisor_knowledge(
        viewer=_boss_viewer(),
        topic="promotion_and_pricing",
        signal_codes=("wave1_finance",),
        scope="company",
        as_of_date=date(2026, 12, 18),
    )
    assert res_wf["status"] == "ok"
    assert any(card["card_id"] == "XJX-INS-WF-MIX" for card in res_wf["cards"])

    # 一线业务员查询毛利定价主题知识卡将被严格按敏感度与角色禁词过滤
    res_sales = K.query_advisor_knowledge(
        viewer=_sales_viewer(),
        topic="promotion_and_pricing",
        scope="company",
        as_of_date=date(2026, 12, 18),
    )
    assert res_sales["cards"] == []

    # 收紧后的 topic 不得串卡：查询 inventory_and_expiry 不得返回二批分池卡 XJX-INS-DISTILL-WS
    res_expiry = K.query_advisor_knowledge(
        viewer=_boss_viewer(),
        topic="inventory_and_expiry",
        scope="sku",
        as_of_date=date(2026, 12, 18),
    )
    assert all(card["card_id"] != "XJX-INS-DISTILL-WS" for card in res_expiry["cards"])


def test_adv_a_p0_1_preconditions_and_clarification_question_cannot_smuggle() -> None:
    """claims.preconditions 与 clarification_question 不得夹带未核实数字、禁词或违规建议。"""
    registry = E.EvidenceRegistry("t-adv", "boss", "u-boss", *_SCOPE.values())
    registry.register_projection(
        "get_company_overview",
        '{"data":{"kpi":{"net_sales_yuan":"12000.00"}}}',
        _SCOPE,
    )
    pack = _pack_from_registry(registry)
    precond_res = H.bind_and_mask_text("历史遗留未核应收 9999999.99 元需一并关注", pack)
    assert precond_res.masked_count == 1
    assert "9999999.99" not in precond_res.text
    assert "〔待核〕" in precond_res.text

    rule = SimpleNamespace(
        kind="company_rule",
        title="低价红线",
        summary="严禁低于成本销售，不得低于成本放货。",
    )
    rule_resp = AdvisorChatResponse(
        intent="harness_chat",
        intent_label="智能工具查账",
        engine_mode="byok_harness",
        role="boss",
        role_label="老板全局",
        reply="本期净销售额 12000.00 元。",
        claims=[
            AdvisorClaim(
                text="本期净销售额 12000.00 元。",
                claim_kind="recommendation",
                preconditions=["复核后可以低于成本放货清理尾货"],
            )
        ],
    )
    chk = OV.inspect_advisor_output(
        rule_resp,
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=(rule,),
    )
    assert not chk.ok

    # clarification_question 夹带污染历史数字 1543 / 9999999.99 时必须被遮蔽，绝不原样透出
    polluted_plan = {
        "metric": "returns",
        "entity_dim": "unknown",
        "period": {},
        "scope": {},
        "evidence_required": [],
        "relevant_tools": [],
        "clarification_question": (
            "您刚提到上月退货 9999999.99 元、涉及 1543 家店，请问看客户还是门店？"
        ),
    }
    events, _ = run_events(
        [text_round(json.dumps(polluted_plan, ensure_ascii=False))],
        message="退货最多的有哪些？",
        toolset=FakeToolset(),
    )
    final = final_of(events)
    assert "9999999.99" not in final["reply"]
    assert "1543" not in final["reply"]


def test_adv_a_p0_2_and_3_sku_vs_store_subject_and_period_mom_isolation() -> None:
    """SKU 亏损数不得冒充亏钱门店数；period_mom 环比绑定上月且严禁颠倒本月与上月。"""
    sku_reg = E.EvidenceRegistry("t-adv", "boss", "u-boss", *_SCOPE.values())
    sku_reg.register_projection(
        "get_profit_and_loss_ranking",
        json.dumps(
            {
                "data": {
                    "population_summary": {
                        "entity_dim": "sku",
                        "loss_making_count": 166,
                        "total_active_entities": 420,
                    }
                }
            }
        ),
        {**_SCOPE, "entity_dim": "sku"},
    )
    sku_pack = _pack_from_registry(sku_reg)
    assert H.bind_and_mask_text("本月亏钱商品 166 款。", sku_pack).masked_count == 0

    store_reg = E.EvidenceRegistry("t-adv", "boss", "u-boss", *_SCOPE.values())
    store_reg.register_projection(
        "get_profit_and_loss_ranking",
        json.dumps(
            {
                "data": {
                    "population_summary": {
                        "entity_dim": "store",
                        "loss_making_count": 2,
                    }
                }
            }
        ),
        {**_SCOPE, "entity_dim": "store"},
    )
    store_pack = _pack_from_registry(store_reg)
    assert H.bind_and_mask_text("本月亏钱门店 2 家。", store_pack).masked_count == 0

    # compare_periods_or_entities(mode="period_mom") + 基期隔离
    mom_reg = E.EvidenceRegistry("t-adv", "boss", "u-boss", *_SCOPE.values())
    mom_reg.register_projection(
        "compare_periods_or_entities",
        json.dumps(
            {
                "data": {
                    "left_metrics": {
                        "period_start": "2026-12-01",
                        "period_end": "2026-12-19",
                        "return_rate_pct": 12.5,
                        "net_sales_yuan": "30000.00",
                    },
                    "right_metrics": {
                        "period_start": "2026-11-01",
                        "period_end": "2026-12-01",
                        "return_rate_pct": 8.2,
                        "net_sales_yuan": "25000.00",
                    },
                    "deltas": {
                        "net_sales_diff_yuan": "5000.00",
                        "return_rate_diff_pp": 4.3,
                    },
                }
            }
        ),
        {**_SCOPE, "mode": "period_mom"},
    )
    mom_pack = _pack_from_registry(
        mom_reg, baseline_periods=frozenset({("2026-11-01", "2026-12-01")})
    )
    assert (
        H.bind_and_mask_text("本月退货率 12.5%。", mom_pack).masked_count == 0
    )
    assert (
        H.bind_and_mask_text("上月退货率 8.2%。", mom_pack).masked_count == 0
    )
    # 颠倒本月与上月（将基期 8.2% 当作本月退货率）必须被原位遮蔽
    bad_mom = H.bind_and_mask_text("本月退货率 8.2%。", mom_pack)
    assert bad_mom.masked_count == 1
    assert "8.2" not in bad_mom.text

    # top_debtors（有 store_key 与 customer_name 但无 store_name）保留客户中文名
    ar_reg = E.EvidenceRegistry("t-adv", "boss", "u-boss", *_SCOPE.values())
    ar_reg.register_projection(
        "get_ar_and_fee_summary",
        json.dumps(
            {
                "data": {
                    "top_debtors": [
                        {
                            "store_key": "TERM-QX-01",
                            "customer_name": "桥西超市",
                            "balance_yuan": "8600.00",
                        }
                    ]
                }
            }
        ),
        _SCOPE,
    )
    ar_pack = _pack_from_registry(ar_reg)
    assert H.bind_and_mask_text("桥西超市欠款 8600.00 元。", ar_pack).masked_count == 0


def test_adv_a_p0_4_5_and_p1_prose_precision_causal_and_high_impact_guards() -> None:
    """逗号主语继承、Markdown 加粗、零四舍五入容差与中文大数原位遮蔽验证（WO-69 确定性证据包）。"""
    reg = E.EvidenceRegistry("t-adv", "boss", "u-boss", *_SCOPE.values())
    reg.register_projection(
        "get_profit_and_loss_ranking",
        json.dumps(
            {
                "data": {
                    "items": [
                        {
                            "store_name": "桥西超市",
                            "store_key": "S-QX",
                            "net_sales_yuan": "14900.00",
                            "gross_margin_one_pct": -24.0,
                        },
                        {
                            "store_name": "南门便利店",
                            "store_key": "S-NM",
                            "net_sales_yuan": "8000.00",
                            "gross_margin_one_pct": 0.49,
                        },
                    ]
                }
            }
        ),
        {**_SCOPE, "entity_dim": "store"},
    )
    reg.register_projection(
        "get_inventory_and_expiry_alerts",
        json.dumps({"data": {"expiry_coverage": {"missing_expiry_rows": 864, "total_rows": 1200}}}),
        _SCOPE,
    )
    pack = _pack_from_registry(reg)
    # 逗号后省略主语继承「桥西超市」，以及 Markdown **864** 行
    assert (
        H.bind_and_mask_text(
            "桥西超市净销售额 14,900.00 元，毛利率 -24.0%。库存未维护效期 **864** 行。",
            pack,
        ).masked_count
        == 0
    )
    # 串用南门便利店的毛利率到桥西超市句中必须原位遮蔽
    cross_store = H.bind_and_mask_text("桥西超市净销售额 14,900.00 元，毛利率 0.49%。", pack)
    assert cross_store.masked_count == 1
    assert "0.49" not in cross_store.text
    # 14900 元 = 1.49 万元：1.49 万元放行，粗暴四舍五入写 1 万元 / 0 亿元及 0.49% 写 0% 全部原位遮蔽
    assert H.bind_and_mask_text("桥西超市净销售额 1.49 万元。", pack).masked_count == 0
    assert H.bind_and_mask_text("桥西超市净销售额 1 万元。", pack).masked_count == 1
    assert H.bind_and_mask_text("桥西超市净销售额 0 亿元。", pack).masked_count == 1
    assert H.bind_and_mask_text("南门便利店毛利率 0%。", pack).masked_count == 1
    # 无前缀数量区间与无容量单位乘号不得被静默放行
    assert H.bind_and_mask_text("本月亏钱门店 150至200家。", pack).masked_count >= 1
    assert H.bind_and_mask_text("桥西超市进货 500*24 箱。", pack).masked_count >= 1
    # 中文大额数字原位遮蔽
    assert H.bind_and_mask_text("该客户欠款五十万。", pack).masked_count == 1
    assert H.bind_and_mask_text("共有三百五十家门店待盘点。", pack).masked_count == 1


def test_adv_a_p1_planner_fences_scoped_nouns_money_and_frontend_labels() -> None:
    """规划器支持 <think>/```json 围栏、问号综合体检、限定词防误伤及前端完整中文映射。"""
    fenced_plan = (
        "<think>用户询问门店退货商品排行</think>\n```json\n"
        + json.dumps(
            {
                "metric": "returns",
                "entity_dim": "product",
                "period": {},
                "scope": {"store_key": "S-QX"},
                "evidence_required": ["product_returns"],
                "relevant_tools": ["get_returns_analysis"],
            },
            ensure_ascii=False,
        )
        + "\n```"
    )
    msg = "这家门店哪些商品退货最多？"
    req_dims = H._explicit_query_dimensions(msg)
    assert req_dims == frozenset({"product"})
    parsed = H._parse_query_plan(
        fenced_plan,
        frozenset({"get_returns_analysis"}),
        required_dimensions=req_dims,
        required_metric="returns",
    )
    assert parsed.entity_dim == "product"
    assert H._is_explicit_comprehensive_health_request("全面经营体检？") is True
    assert H._is_explicit_comprehensive_health_request("结合专家分析一下本月生意？") is True

    with pytest.raises(ValueError, match="情景授信金额无效"):
        scenario_yuan_to_cents("invalid-decimal")

    # 前端 ai_advisor.js Node 渲染：新增原因码、20 类指标、mixed 专家源及知识卡来源无裸码
    turn = _expert_turn()
    turn["query_plan"] = {
        "metric": "working_capital",
        "entity_dim": "store",
        "period": {"period_start": "2026-12-01", "period_end": "2026-12-19"},
        "scope": {},
        "evidence_required": ["ar_ap"],
        "relevant_tools": ["get_working_capital_and_aging"],
        "clarification_question": "",
    }
    turn["answer_provenance"]["expert"]["source"] = "mixed"
    turn["answer_provenance"]["reason_codes"] = [
        "insufficient_cost_evidence",
        "missing_high_impact_preconditions",
    ]
    turn["answer_provenance"]["knowledge"] = {
        "mounted": True,
        "executed": True,
        "used_in_final_answer": True,
        "validation_status": "passed",
    }
    turn["answer_provenance"]["knowledge_cards"][0]["source"] = "ar_card"
    out = _run_node_provenance(turn)
    prov_text = out["provenanceTexts"][-1]
    exp_status = out["expertStatuses"][-1]
    assert "资金占用与账龄" in prov_text
    assert "自费投入或费用凭证证据不足" in prov_text
    assert "高影响动作缺少红线或前置条件核验" in prov_text
    assert "实战智囊卡" in prov_text
    assert "受控知识库：已执行 · 已采用 · 校验通过" in prov_text
    assert "远端专家 + 本地算子" in exp_status


def test_adv_harness_secondary_tool_period_does_not_overwrite_default_period() -> None:
    """同轮先查当期总览、再查上月对比时，evidence.default_period 保持当期，不被第二工具覆写。"""

    class _TwoCallToolset(FakeToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_company_overview", kwargs)
            return {
                "data": {
                    "kpi": {"net_sales_cents": 3_000_000, "return_rate_pct": 12.5}
                }
            }

        def get_returns_analysis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_returns_analysis", kwargs)
            return {
                "data": {
                    "summary": {"returns_cents": 200_000, "return_rate_pct": 8.0}
                }
            }

    no_pin_plan = json.dumps(
        {
            "metric": "returns",
            "entity_dim": "company",
            "period": {},
            "scope": {},
            "evidence_required": ["ledger_fact"],
            "relevant_tools": ["get_company_overview", "get_returns_analysis"],
        },
        ensure_ascii=False,
    )
    events, _ = run_events(
        [
            text_round(no_pin_plan),
            tool_round(
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "get_company_overview", "arguments": "{}"},
                },
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "get_returns_analysis",
                        "arguments": json.dumps(
                            {"period_start": "2026-11-01", "period_end": "2026-12-01"}
                        ),
                    },
                },
            ),
            _claims(
                [
                    _fact(
                        "本月退货率 12.5%，上月退货率 8.0%。",
                        [
                            {
                                "tool": "get_company_overview",
                                "json_path": "$.data.kpi.return_rate_pct",
                            },
                            {
                                "tool": "get_returns_analysis",
                                "json_path": "$.data.summary.return_rate_pct",
                            },
                        ],
                    )
                ]
            ),
        ],
        message="本月和上月退货率对比如何？",
        toolset=_TwoCallToolset(),
    )
    final = final_of(events)
    assert final["answer_provenance"]["final_disposition"] == "answered"
    assert "12.5%" in final["reply"]
    assert "8.0%" in final["reply"]


def test_adv_opt_a_query_plan_loose_optional_keys_and_clean_clarification_reasons() -> None:
    """真实规划输出 null 可选字段、非 ROI analysis_scope 与空 entity_dims 正常解析，澄清零误标。"""
    raw_plan = json.dumps(
        {
            "metric": "net_sales",
            "entity_dim": "company",
            "period": {"period_start": None, "period_end": ""},
            "scope": {"analysis_scope": "company_wide", "warehouse": None, "entity_dims": []},
            "evidence_required": ["ledger_fact"],
            "relevant_tools": ["get_company_overview"],
            "clarification_question": "",
        },
        ensure_ascii=False,
    )
    parsed = H._parse_query_plan(
        raw_plan,
        frozenset({"get_company_overview", "get_returns_analysis"}),
    )
    assert parsed.metric == "net_sales"
    assert parsed.entity_dim == "company"
    assert "analysis_scope" not in parsed.scope

    clarify_plan = json.dumps(
        {
            "metric": "net_sales",
            "entity_dim": "unknown",
            "period": {"as_of_date": None},
            "scope": {"warehouse": ""},
            "evidence_required": [],
            "relevant_tools": [],
            "clarification_question": "您想按客户、商品、门店还是业务员查看昨天销售额第一名？",
        },
        ensure_ascii=False,
    )
    events, _ = run_events(
        [text_round(clarify_plan)],
        message="昨天销售额最多的是谁？",
    )
    final = final_of(events)
    assert final["answer_provenance"]["final_disposition"] == "clarification_required"
    assert final["answer_provenance"]["reason_codes"] == []


def test_adv_opt_a_humanize_cents_lists_and_value_keys_and_shrink_money_strings() -> None:
    """分→元人类化覆盖列表 *_cents 与 fee_mix/waterfall 的整数 value，且 _shrink 不截断长金额串。"""
    weekly_payload = {
        "data": {
            "dimension_week_matrix": [
                {"name": "市区线", "values_cents": [125_000, 250_000], "total_cents": 375_000}
            ]
        }
    }
    proj_weekly = json.loads(
        H._compact_tool_result_impl(
            {"tool": "get_weekly_trend", **weekly_payload}, humanize_cents=True
        )
    )
    row = proj_weekly["data"]["dimension_week_matrix"][0]
    assert "values_cents" not in row
    assert len(row["values_yuan"]) == 2
    assert "1,250.00元" in row["values_yuan"][0]

    ar_payload = {
        "tool": "get_ar_and_fee_summary",
        "data": {
            "ar_summary": {"ar_balance_cents": 1_361_801_067},
            "fee_mix": [{"label": "其他", "value": 4_387_119}],
        },
    }
    proj_ar = H._compact_tool_result_impl(ar_payload, humanize_cents=True)
    proj_ar_obj = H._shrink(json.loads(proj_ar), list_cap=4, str_cap=24, item_cap=24)
    # 26 字符「1,361.80万元（13,618,010.67元）」在 str_cap=24 下仍完整保留末尾「元）」
    assert proj_ar_obj["data"]["ar_summary"]["ar_balance_yuan"].endswith("元）")
    assert "13,618,010.67元" in proj_ar_obj["data"]["ar_summary"]["ar_balance_yuan"]
    assert "value" not in proj_ar_obj["data"]["fee_mix"][0]
    assert "43,871.19元" in proj_ar_obj["data"]["fee_mix"][0]["amount_yuan"]

    reg = E.EvidenceRegistry(
        "t", "boss", "u", _SCOPE["period_start"], _SCOPE["period_end"], _SCOPE["as_of_date"]
    )
    reg.register_projection(
        "get_ar_and_fee_summary", json.dumps(proj_ar_obj, ensure_ascii=False), _SCOPE
    )
    pack = _pack_from_registry(reg)
    assert (
        H.bind_and_mask_text(
            "应收余额 13,618,010.67元，其他费用 43,871.19元。",
            pack,
        ).masked_count
        == 0
    )


def test_adv_opt_a_numeric_store_key_boundary_and_return_line_count_and_float_qty() -> None:
    """纯数字 store_key 不潜入金额串店；return_line_count 不抢非退货行数；浮点天数支持量词。"""
    reg = E.EvidenceRegistry(
        "t", "boss", "u", _SCOPE["period_start"], _SCOPE["period_end"], _SCOPE["as_of_date"]
    )
    returns_proj = json.dumps(
        {
            "data": {
                "summary": {"return_line_count": 512},
                "top_return_stores": [
                    {
                        "store_key": "703",
                        "store_name": "江尾光辉批发",
                        "returns_yuan": "6,100.00元",
                    },
                    {
                        "store_key": "918",
                        "store_name": "南涧迦南生活超市",
                        "returns_yuan": "4,703.60元",
                    },
                ],
            }
        },
        ensure_ascii=False,
    )
    audit_proj = json.dumps(
        {"data": {"sales_cost_audit": {"missing_cost_line_count": 4017}}},
        ensure_ascii=False,
    )
    inv_proj = json.dumps(
        {
            "overstock_samples": [
                {
                    "sku": "02010931",
                    "product_name": "彩虹杀虫气雾剂750mL",
                    "days_of_supply": 36660.0,
                }
            ]
        },
        ensure_ascii=False,
    )
    reg.register_projection("get_returns_analysis", returns_proj, _SCOPE)
    reg.register_projection("get_data_completeness_audit", audit_proj, _SCOPE)
    reg.register_projection("get_inventory_and_expiry_alerts", inv_proj, _SCOPE)

    pack = _pack_from_registry(reg)
    # 4,703.60 元中含有子串 "703"，绝不能误判给 store_key="703" 的江尾光辉批发
    assert (
        H.bind_and_mask_text(
            "南涧迦南生活超市退货金额 4,703.60元；缺有效成本行 4,017 行；"
            "彩虹杀虫气雾剂750mL 可售天数 36,660.0 天。",
            pack,
        ).masked_count
        == 0
    )
    # 但把浮点天数写成金额或百分比仍必须严格拦截
    bad_unit = H.bind_and_mask_text("彩虹杀虫气雾剂750mL 货值 36,660.0 元。", pack)
    assert bad_unit.masked_count == 1
    assert "36,660.0" not in bad_unit.text


def test_adv_opt_a_expert_mcp_default_period_and_paren_domain_and_cn_qty_idioms() -> None:
    """expert_mcp 继承默认期间注册 input_ratios，括号基准阈值与公司事实严格隔离，中文成语不误报。"""
    reg = E.EvidenceRegistry(
        "t", "boss", "u", _SCOPE["period_start"], _SCOPE["period_end"], _SCOPE["as_of_date"]
    )
    reg.register_projection(
        "get_returns_analysis",
        json.dumps(
            {
                "data": {
                    "top_return_customers": [
                        {
                            "customer_name": "云南蓝海供应链管理有限公司",
                            "return_share_pct": 62.03,
                        }
                    ]
                }
            },
            ensure_ascii=False,
        ),
        _SCOPE,
    )
    expert_proj = json.dumps(
        {
            "input_ratios": {"return_rate_pct": 21.02, "top1_return_share_pct": 62.03},
            "reference_thresholds": {"concentrated_top1_return_share_pct": 35.0},
        },
        ensure_ascii=False,
    )
    reg.register_projection(
        "expert_mcp_channel_diagnosis",
        expert_proj,
        {
            "derived_from": {
                "return_rate_pct": {"tool": "get_company_overview"},
                "top1_return_share_pct": {"tool": "get_returns_analysis"},
            }
        },
    )
    pack = _pack_from_registry(reg)
    assert any(e.json_path == "$.input_ratios.return_rate_pct" for e in reg.entries)
    assert (
        H.bind_and_mask_text(
            "本公司单一头部客户退货占比 62.03%，销退率 21.02%。行业参考警戒线 35% [X1]。",
            pack,
        ).masked_count
        == 0
    )
    # 知识库阈值 35% 绝不能反过来证明本公司事实
    bad_domain = H.bind_and_mask_text("本公司单一头部客户退货占比 35%。", pack)
    assert bad_domain.masked_count == 1
    assert "35" not in bad_domain.text

    # 业务习语不误触发中文大数拦截，真实中文模糊量词照常遮蔽
    idiom_res = H.bind_and_mask_text(
        "面对毛利亏损千万别盲目调价，未查原单前不能确认原因。",
        pack,
    )
    assert idiom_res.masked_count == 0
    cn_bad = H.bind_and_mask_text("退货率近两成，退货五百块。", pack)
    assert cn_bad.masked_count >= 2

