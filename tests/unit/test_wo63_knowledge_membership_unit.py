"""WO-63 Task 5：受控知识、高影响建议与会员权益单元测试。"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from shangmao.api import advisor_harness as H
from shangmao.api import advisor_knowledge as K
from shangmao.api import expert_membership_mcp as M
from shangmao.api.cloud_advisor import CloudAdvisorConfigRow, CloudAdvisorError
from shangmao.api.cockpit_schemas import AdvisorClaim
from shangmao.auth.viewer import ViewerContext
from shangmao.knowledge.v2_insight_cards import build_insight_card_library
from shangmao.updater import trust as updater_trust

pytestmark = pytest.mark.unit

TID = "t_wo63_task5_unit"
SH_TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=SH_TZ)


def _cfg(*, instance_id: str = "inst_legacy_synthetic") -> CloudAdvisorConfigRow:
    return CloudAdvisorConfigRow(
        tenant_id=TID,
        cloud_enabled=True,
        cloud_base_url="https://expert.invalid",
        instance_id=instance_id,
        activated_at="2025-12-01T08:00:00+08:00",
        consent_accepted_at="2025-12-01T08:00:00+08:00",
        allowed_roles=("boss", "admin"),
        byok_enabled=True,
        byok_provider="deepseek",
        byok_base_url="https://api.deepseek.com/v1",
        byok_model="deepseek-chat",
    )


def _signed_ticket(
    private_key: Ed25519PrivateKey,
    *,
    subscription_id: str = "sub_wo63_synthetic",
    product_scope: Any = "expert_membership_mcp",
    not_before: str | None = "2026-01-01T00:00:00+08:00",
    expires_at: str | None = "2027-12-31T23:59:59+08:00",
    tenant_id: str | None = TID,
    instance_id: str | None = None,
    ticket_type: str = "subscription",
) -> str:
    payload = {
        "subscription_id": subscription_id,
        "product_scope": product_scope,
        "not_before": not_before,
        "expires_at": expires_at,
        "tenant_id": tenant_id,
        "instance_id": instance_id,
        "ticket_type": ticket_type,
        "plan_label": "合成专家会员",
    }
    payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    signature = private_key.sign(payload_bytes)
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode().rstrip("=")
    sig_b64 = base64.urlsafe_b64encode(signature).decode().rstrip("=")
    return f"zkm1.{updater_trust.OFFICIAL_MEMBERSHIP_KEY_ID}.{payload_b64}.{sig_b64}"


@pytest.fixture
def signing_key(monkeypatch: pytest.MonkeyPatch) -> Ed25519PrivateKey:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    monkeypatch.setitem(
        updater_trust.OFFICIAL_TRUSTED_PUBKEYS,
        updater_trust.OFFICIAL_MEMBERSHIP_KEY_ID,
        base64.b64encode(public_key).decode(),
    )
    return private_key


def _activate(
    ticket: str,
    config_dir: Path,
    *,
    tenant_id: str = TID,
    cfg: CloudAdvisorConfigRow | None = None,
) -> M.ExpertMembershipView:
    return M.activate_or_renew_expert_membership(
        tenant_id=tenant_id,
        actor_user_id="u_boss",
        subscription_code=ticket,
        mcp_base_url="",
        consent_accepted=True,
        config_dir=config_dir,
        cfg=cfg,
        now_dt=NOW,
    )


def test_legacy_instance_requires_explicit_signed_migration(
    tmp_path: Path, signing_key: Ed25519PrivateKey
) -> None:
    legacy = _cfg()
    view = M.resolve_expert_membership_view(
        tenant_id=TID, cfg=legacy, config_dir=tmp_path, now_dt=NOW
    )
    assert view.status == "inactive"
    assert view.mcp_mounted is False
    assert view.status_reason == "signed_migration_required"

    ticket = _signed_ticket(
        signing_key,
        tenant_id=TID,
        instance_id="inst_legacy_synthetic",
        ticket_type="legacy_migration",
        not_before="2025-01-01T00:00:00+08:00",
        expires_at="2027-06-30T23:59:59+08:00",
    )
    migrated = _activate(ticket, tmp_path, cfg=legacy)
    assert migrated.status == "active"
    assert migrated.activation_source == "legacy_migration"
    assert migrated.expires_date == "2027-06-30"

    paused = M.set_expert_membership_enabled(
        tenant_id=TID,
        actor_user_id="u_boss",
        enabled=False,
        cfg=legacy,
        config_dir=tmp_path,
    )
    assert paused.status == "active" and paused.mcp_mounted is False
    resumed = M.set_expert_membership_enabled(
        tenant_id=TID,
        actor_user_id="u_boss",
        enabled=True,
        cfg=legacy,
        config_dir=tmp_path,
    )
    assert resumed.mcp_mounted is True
    assert resumed.activation_source == "legacy_migration"


@pytest.mark.parametrize(
    ("override", "expected_code"),
    [
        ({"not_before": "2027-01-01T00:00:00+08:00"}, "subscription_not_yet_valid"),
        (
            {
                "not_before": "2025-01-01T00:00:00+08:00",
                "expires_at": "2026-01-01T00:00:00+08:00",
            },
            "subscription_expired",
        ),
        ({"product_scope": "unrelated_product"}, "invalid_subscription_product"),
        ({"tenant_id": "t_other"}, "subscription_tenant_mismatch"),
        ({"instance_id": "inst_other"}, "subscription_instance_mismatch"),
        ({"subscription_id": ""}, "invalid_subscription_code"),
        ({"not_before": None}, "invalid_subscription_code"),
        ({"tenant_id": None, "instance_id": None}, "invalid_subscription_code"),
    ],
)
def test_signed_ticket_scope_time_and_binding_fail_closed(
    override: dict[str, Any],
    expected_code: str,
    tmp_path: Path,
    signing_key: Ed25519PrivateKey,
) -> None:
    values: dict[str, Any] = {
        "tenant_id": TID,
        "instance_id": "inst_legacy_synthetic",
    }
    values.update(override)
    ticket = _signed_ticket(signing_key, **values)
    with pytest.raises(CloudAdvisorError) as caught:
        _activate(ticket, tmp_path, cfg=_cfg())
    assert caught.value.code == expected_code


def test_same_ticket_is_idempotent_and_cross_tenant_replay_is_rejected(
    tmp_path: Path, signing_key: Ed25519PrivateKey
) -> None:
    ticket = _signed_ticket(signing_key)
    first = _activate(ticket, tmp_path)
    paused = M.set_expert_membership_enabled(
        tenant_id=TID, actor_user_id="u_boss", enabled=False, config_dir=tmp_path
    )
    assert paused.mcp_mounted is False
    repeated = _activate(ticket, tmp_path)
    assert repeated.subscription_id == first.subscription_id
    assert repeated.activated_at == first.activated_at
    assert repeated.mcp_mounted is False

    with pytest.raises(CloudAdvisorError) as caught:
        _activate(ticket, tmp_path, tenant_id="t_other")
    assert caught.value.code == "subscription_replay"

    stored = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (tmp_path / "byok").rglob("*.json")
    )
    assert ticket not in stored
    assert "sub_wo63_synthetic" in stored
    membership = json.loads(
        (tmp_path / "byok" / f"{TID}_expert_membership.json").read_text(encoding="utf-8")
    )
    assert "subscription_code" not in membership
    assert membership["ticket_fingerprint"]
    assert membership["code_masked"] == "签名票已核验"


def test_legacy_instance_cannot_use_regular_subscription_as_migration(
    tmp_path: Path, signing_key: Ed25519PrivateKey
) -> None:
    ticket = _signed_ticket(signing_key, instance_id="inst_legacy_synthetic")
    with pytest.raises(CloudAdvisorError) as caught:
        _activate(ticket, tmp_path, cfg=_cfg())
    assert caught.value.code == "signed_migration_required"


def test_pre_task5_unbound_membership_record_requires_signed_reactivation(
    tmp_path: Path,
) -> None:
    M._atomic_write_private_json(
        tmp_path / "byok" / f"{TID}_expert_membership.json",
        {
            "version": 1,
            "tenant_id": TID,
            "enabled": True,
            "plan_label": "合成旧版会员",
            "subscription_id": "sub_unbound_legacy",
            "code_masked": "zkm1****legacy",
            "activated_at": "2026-01-01T00:00:00+08:00",
            "expires_at": "2027-12-31T23:59:59+08:00",
            "consent_accepted": True,
            "accepted_by": "u_boss",
        },
    )
    view = M.resolve_expert_membership_view(
        tenant_id=TID, cfg=_cfg(), config_dir=tmp_path, now_dt=NOW
    )
    assert view.status == "inactive"
    assert view.mcp_mounted is False
    assert view.status_reason == "signed_migration_required"


def _viewer(role: str = "boss") -> ViewerContext:
    return ViewerContext(
        tenant_id=TID,
        user_id=f"u_{role}",
        username=f"user_{role}",
        role=role,
        is_demo=False,
        auth_method="session",
    )


def _synthetic_card(
    *,
    item_id: str = "XJX-SYNTH-REBATE",
    review_by_date: str = "2027-12-31",
    scopes: list[str] | None = None,
    industries: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "item_id": item_id,
        "source_kind": "wx_original",
        "license_ref": "XJX-LIC-2026-SYNTH-001",
        "source_ref": "wx_original://synthetic_rebate_framework",
        "title": "合成返利核查框架",
        "card_kind": "framing_only",
        "is_fact_override": False,
        "signal_codes": ["fee_double_count", "wave1_finance"],
        "allowed_roles": ["boss", "finance"],
        "framing_hypothesis": "先核对票面折让与后台返利是否属于同笔支持，再检查是否重复确认。",
        "applicable_conditions": ["具备合成折让明细与合成返利台账"],
        "verifiable_metric_signals": ["核对合成凭证的守恒状态"],
        "counter_examples": ["跨期确认节奏可能造成表面差异，需先核对凭证期间"],
        "required_verify_docs": ["合成原始凭证全文不得随卡片返回"],
        "maintainer": "synthetic_governance",
        "review_by_date": review_by_date,
        "source_scope": "纯合成行业框架，非本公司实绩",
        "version": "2026.1",
        "updated_at": min("2026-12-01", review_by_date),
        "topics": ["rebate_and_fees"],
        "industries": industries or ["fmcg", "beverage"],
        "scopes": scopes or ["company"],
    }


def _synthetic_library(*, review_by_date: str = "2027-12-31") -> Any:
    return build_insight_card_library(
        {
            "schema_version": "2.1.0",
            "library_name": "wo63_synthetic_only",
            "license_registry": {
                "XJX-LIC-2026-SYNTH-001": {
                    "source_kind": "wx_original",
                    "licensor": "synthetic_editorial",
                    "valid_until": "2027-12-31",
                }
            },
            "cards": [_synthetic_card(review_by_date=review_by_date)],
        },
        as_of_date=date(2026, 12, 20),
        allow_expired=True,
    )


def test_controlled_knowledge_query_returns_only_versioned_whitelisted_cards() -> None:
    result = K.query_advisor_knowledge(
        viewer=_viewer(),
        topic="rebate_and_fees",
        industry="beverage",
        signal_codes=["fee_double_count"],
        scope="company",
        as_of_date=date(2026, 12, 20),
        library=_synthetic_library(),
    )
    assert result["status"] == "ok"
    assert result["evidence_domain"] == "knowledge_reference"
    assert len(result["cards"]) == 1
    card = result["cards"][0]
    assert set(card) == {
        "card_id",
        "title",
        "analysis_framework",
        "counter_examples",
        "source",
        "license",
        "version",
        "updated_at",
        "valid_until",
    }
    assert card["card_id"] == "XJX-SYNTH-REBATE"
    assert card["source"]["source_ref"] == "wx_original://synthetic_rebate_framework"
    assert card["license"]["license_ref"] == "XJX-LIC-2026-SYNTH-001"
    assert card["version"] == "2026.1"
    assert card["updated_at"] == "2026-12-01"
    assert card["valid_until"] == "2027-12-31"
    assert "原始凭证全文" not in json.dumps(result, ensure_ascii=False)
    assert result["evidence_refs"][0]["card_id"] == "XJX-SYNTH-REBATE"
    assert result["evidence_refs"][0]["source_ref"].endswith("synthetic_rebate_framework")


@pytest.mark.parametrize(
    ("role", "industry", "scope", "review_by_date"),
    [
        ("sales", "beverage", "company", "2027-12-31"),
        ("boss", "snacks", "company", "2027-12-31"),
        ("boss", "beverage", "store", "2027-12-31"),
        ("boss", "beverage", "company", "2025-12-31"),
    ],
)
def test_knowledge_unauthorized_expired_and_out_of_scope_fail_closed(
    role: str, industry: str, scope: str, review_by_date: str
) -> None:
    result = K.query_advisor_knowledge(
        viewer=_viewer(role),
        topic="rebate_and_fees",
        industry=industry,
        signal_codes=["fee_double_count"],
        scope=scope,
        as_of_date=date(2026, 12, 20),
        library=_synthetic_library(review_by_date=review_by_date),
    )
    assert result["status"] == "no_applicable_knowledge"
    assert result["cards"] == []
    assert result["evidence_refs"] == []
    assert "通用" not in json.dumps(result, ensure_ascii=False)


def test_knowledge_tool_schema_has_no_identity_intent_sql_or_path_input() -> None:
    spec = H.ALL_TOOL_SPECS["query_advisor_knowledge"]
    assert set(spec.parameters) == {"topic", "industry", "signal_codes", "scope"}
    forbidden = {"tenant_id", "role", "user_id", "intent", "query", "sql", "path", "regex"}
    assert forbidden.isdisjoint(spec.parameters)
    assert "query_advisor_knowledge" in H._allowed_tools_for_role("sales")


def test_knowledge_result_cannot_override_ledger_facts() -> None:
    result = K.query_advisor_knowledge(
        viewer=_viewer(),
        topic="rebate_and_fees",
        industry="fmcg",
        signal_codes=["fee_double_count"],
        scope="company",
        as_of_date=date(2026, 12, 20),
        library=_synthetic_library(),
    )
    serialized = json.dumps(result, ensure_ascii=False)
    assert result["evidence_domain"] == "knowledge_reference"
    assert "ledger_fact" not in serialized
    assert "is_fact_override" not in serialized
    assert "override_ledger" not in serialized


_EVIDENCE_ARGS = {
    "period_start": "2026-12-01",
    "period_end": "2027-01-01",
    "as_of_date": "2026-12-20",
}


def _margin_inventory_registry(
    *, entity_dim: str = "customer", entity_key: str = "C-TARGET"
) -> Any:
    registry = H.EvidenceRegistry("t", "boss", "u")
    scope = {"dim_key": entity_dim, "dim_node": entity_key}
    registry.register_projection(
        "get_company_overview",
        '{"data":{"kpi":{"gross_margin_one_pct":12.0}}}',
        {**_EVIDENCE_ARGS, **scope},
    )
    registry.register_projection(
        "get_inventory_and_expiry_alerts",
        '{"data":{"inventory_summary":{"on_hand_qty":8}}}',
        {**_EVIDENCE_ARGS, **scope},
    )
    return registry


def _margin_inventory_calls() -> list[Any]:
    return [
        (
            "get_company_overview",
            {"data": {"kpi": {"gross_margin_one_pct": 12.0}}},
            {},
        ),
        (
            "get_inventory_and_expiry_alerts",
            {"data": {"inventory_summary": {"on_hand_qty": 8}}},
            {},
        ),
    ]


def _common_preconditions() -> list[str]:
    return [
        "已核公司红线",
        "已核相关毛利证据",
        "已核相关库存证据",
        "已明确适用范围",
        "须经人工确认",
    ]


def test_structured_high_impact_claim_requires_preconditions_and_evidence() -> None:
    claim = AdvisorClaim(
        text="建议停供该客户。",
        claim_kind="recommendation",
        evidence_refs=[],
        preconditions=[],
    )
    problems = H._validate_structured_claims(
        [claim], _margin_inventory_registry(), ()
    )
    assert any(p.problem_code == "missing_high_impact_preconditions" for p in problems)


def test_structured_legitimate_stop_supply_claim_passes() -> None:
    claim = AdvisorClaim(
        text="可选行动：完成前置核验并经人工确认后停供客户 C-TARGET。",
        claim_kind="recommendation",
        evidence_refs=[
            {
                "tool": "get_company_overview",
                "json_path": "$.data.kpi.gross_margin_one_pct",
            },
            {
                "tool": "get_inventory_and_expiry_alerts",
                "json_path": "$.data.inventory_summary.on_hand_qty",
            },
        ],
        preconditions=_common_preconditions(),
    )
    assert H._validate_structured_claims([claim], _margin_inventory_registry(), ()) == []


@pytest.mark.parametrize(
    "text",
    [
        "折扣政策本身在制造退货。",
        "返利应收对不上账。",
        "倒挂是价格问题，不是成本问题。",
        "目标未配置，所以返利应收对不上账。",
        "返利接口 not_connected，已经造成账务异常。",
        "折扣政策本身在制造退货；其他事项待核。",
    ],
)
def test_unqualified_causal_and_unconfigured_claims_are_blocked(text: str) -> None:
    problems = H._natural_language_advice_problems([text], executed=())
    assert any(p.kind == "causal_overclaim" for p in problems)


@pytest.mark.parametrize(
    "text",
    [
        "折扣政策可能制造退货，需现场核实。",
        "返利应收是否对不上账待验证，不能由目标未配置推导。",
        "倒挂可能是价格问题，也可能涉及成本，需核验交易成本和价盘。",
        "目标未配置只表示未配置，不代表对账不平。",
    ],
)
def test_qualified_hypotheses_and_configuration_boundaries_pass(text: str) -> None:
    assert H._natural_language_advice_problems([text], executed=()) == []


def test_natural_causal_without_reference_stays_hypothesis_even_with_field_fact() -> None:
    executed = [
        (
            "run_growth_meta_diagnosis",
            {"company_customer_facts": [{"fact_text": "合成现场确认折扣执行方式"}]},
            (),
        )
    ]
    problems = H._natural_language_advice_problems(
        ["现场记录已核折扣政策本身在制造退货。"], executed=executed
    )
    assert any(p.kind == "causal_overclaim" for p in problems)
    assert H._natural_language_advice_problems(
        ["折扣政策可能制造退货，需现场核实。"], executed=executed
    ) == []


def test_natural_stop_supply_requires_evidence_or_precheck() -> None:
    direct = H._natural_language_advice_problems(["建议立即停供该客户。"], executed=())
    assert any(p.kind == "high_impact_preconditions" for p in direct)
    for bypass in (
        "不得违反公司红线，直接停供该客户。",
        "建议先核查再决定，并立即停供该客户。",
    ):
        assert any(
            p.kind == "high_impact_preconditions"
            for p in H._natural_language_advice_problems([bypass], executed=())
        )
    precheck = "建议先核查公司红线、相关毛利与库存证据，明确适用范围后再决定是否停供。"
    assert H._natural_language_advice_problems([precheck], executed=()) == []
    legal = (
        "可选行动：已核公司红线、相关毛利与库存证据并明确适用范围，"
        "经人工确认后停供客户 C-TARGET。"
    )
    assert H._natural_language_advice_problems(
        [legal], executed=_margin_inventory_calls(), grounds=_margin_inventory_registry()
    ) == []


def test_verified_action_observation_is_not_mistaken_for_new_advice() -> None:
    observed = "已核事实：该客户上期已停供，本期是否恢复仍待核。"
    assert H._natural_language_advice_problems(
        [observed], executed=_margin_inventory_calls()
    ) == []
    advised = "已核事实：该客户上期已停供；建议立即停供另一客户。"
    assert any(
        p.kind == "high_impact_preconditions"
        for p in H._natural_language_advice_problems([advised], executed=())
    )


def test_bundle_sale_requires_deterministic_bundle_margin_evidence() -> None:
    text = (
        "可选行动：已核公司红线、相关毛利与库存证据，完成组合毛利确定性测算，"
        "明确适用范围并经人工确认后对客户 C-TARGET 组合出货。"
    )
    assert any(
        p.kind == "high_impact_preconditions"
        for p in H._natural_language_advice_problems([text], executed=_margin_inventory_calls())
    )
    bundle_grounds = _margin_inventory_registry()
    bundle_grounds.register_projection(
        "expert_mcp_store_breakeven_and_sku_btkq",
        '{"derived_scenario":{"bundle_gross_margin_pct":12.0}}',
        {**_EVIDENCE_ARGS, "dim_key": "customer", "dim_node": "C-TARGET"},
    )
    assert H._natural_language_advice_problems(
        [text], executed=_margin_inventory_calls(), grounds=bundle_grounds
    ) == []
    assert any(
        p.kind == "high_impact_preconditions"
        for p in H._natural_language_advice_problems(
            ["必须绑定高毛利副品组合出货。"],
            executed=_margin_inventory_calls(),
            grounds=bundle_grounds,
        )
    )


_EXEMPTION_MARKERS = ["品牌必配", "重点客户指定", "品类完整", "新品<90天", "无替代"]


@pytest.mark.parametrize("missing", _EXEMPTION_MARKERS)
def test_sku_clearance_requires_each_of_five_exemptions(missing: str) -> None:
    markers = [marker for marker in _EXEMPTION_MARKERS if marker != missing]
    text = (
        "可选行动：已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认，"
        f"已完成{'、'.join(markers)}核验后清退该 SKU。"
    )
    problems = H._natural_language_advice_problems(
        [text], executed=_margin_inventory_calls()
    )
    assert any(p.kind == "high_impact_preconditions" for p in problems)


def test_sku_clearance_with_all_exemptions_and_precheck_can_pass() -> None:
    legal = (
        "可选行动：已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认，"
        "品牌必配已核、重点客户指定已核、品类完整已核、新品<90天已核、无替代已核，"
        "五项均有独立证据后清退 SKU-SYNTH。"
    )
    assert H._natural_language_advice_problems(
        [legal], executed=_margin_inventory_calls(), grounds=_exemption_registry()
    ) == []
    precheck = "建议先测算并核查五项豁免，再决定是否清退该 SKU。"
    assert H._natural_language_advice_problems([precheck], executed=()) == []


def test_expert_framework_removes_unconditional_bundle_and_clearance_actions(
    tmp_path: Path,
) -> None:
    from tests.unit.test_wo63_expert_unit import _membership

    result = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_membership(),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args={
            "gross_margin_pct": 12.0,
            "scenario_input": {"visit_delivery_cost_yuan": 45, "monthly_visits": 4},
        },
        config_dir=tmp_path,
    )
    framework = json.dumps(result["sku_btkq_framework"], ensure_ascii=False)
    assert "必须绑定高毛利副品组合出货" not in framework
    assert "组合毛利确定性测算" in framework
    for marker in _EXEMPTION_MARKERS:
        assert marker in framework
    assert "人工确认" in framework


@pytest.mark.parametrize(
    "text",
    [
        "不建议盲目停供；建议立即停供该客户。",
        "建议先核查再决定是否停供；同时停供另一客户。",
    ],
)
def test_negative_or_precheck_clause_does_not_exempt_independent_action(text: str) -> None:
    problems = H._natural_language_advice_problems([text], executed=())
    assert any(p.kind == "high_impact_preconditions" for p in problems)
    claim = AdvisorClaim(text=text, claim_kind="recommendation", evidence_refs=[])
    structured = H._validate_structured_claims([claim], _margin_inventory_registry(), ())
    assert any(p.problem_code == "missing_high_impact_preconditions" for p in structured)


def test_structured_configuration_cause_requires_actual_field_evidence() -> None:
    claim = AdvisorClaim(
        text="目标未配置，说明返利应收异常。",
        claim_kind="fact",
        evidence_refs=[
            {"tool": "get_company_overview", "json_path": "$.data.kpi.gross_margin_one_pct"}
        ],
    )
    problems = H._validate_structured_claims(
        [claim], _margin_inventory_registry(), (), executed=()
    )
    assert any(p.problem_code == "causal_claim_requires_field_evidence" for p in problems)


def test_structured_causal_fact_with_actual_field_evidence_passes() -> None:
    claim = AdvisorClaim(
        text="现场记录已核折扣政策本身在制造退货。",
        claim_kind="fact",
        evidence_refs=[_field_ref()],
    )
    fact = _field_fact()
    fact.update(
        fact_text="合成现场确认折扣政策导致退货",
        subject="折扣政策",
        cause="折扣政策",
        outcome="退货",
        relation_type="causal",
    )
    executed = [("run_growth_meta_diagnosis", {"company_customer_facts": [fact]}, ())]
    assert H._validate_structured_claims(
        [claim], _margin_inventory_registry(), (), executed=executed
    ) == []


def test_structured_causal_fact_rejects_unrelated_numeric_and_field_evidence() -> None:
    claim = AdvisorClaim(
        text="现场记录已核折扣政策本身在制造退货。",
        claim_kind="fact",
        evidence_refs=[
            {"tool": "get_company_overview", "json_path": "$.data.kpi.gross_margin_one_pct"}
        ],
    )
    executed = [("run_growth_meta_diagnosis", {"company_customer_facts": [_field_fact()]}, ())]
    problems = H._validate_structured_claims(
        [claim], _margin_inventory_registry(), (), executed=executed
    )
    assert any(p.problem_code == "causal_claim_requires_field_evidence" for p in problems)


@pytest.mark.parametrize(
    "override",
    [
        {"entity_key": "store-a"},
        {"period_start": "2026-11-01"},
        {"json_path": "$.company_customer_facts[1].fact_text"},
    ],
)
def test_structured_field_evidence_rejects_wrong_object_period_or_path(
    override: dict[str, Any],
) -> None:
    claim = AdvisorClaim(
        text="现场记录已核折扣政策本身在制造退货。",
        claim_kind="fact",
        evidence_refs=[_field_ref(**override)],
    )
    executed = [("run_growth_meta_diagnosis", {"company_customer_facts": [_field_fact()]}, ())]
    problems = H._validate_structured_claims(
        [claim], _margin_inventory_registry(), (), executed=executed
    )
    assert any(p.problem_code == "causal_claim_requires_field_evidence" for p in problems)


@pytest.mark.parametrize("pending_marker", _EXEMPTION_MARKERS)
def test_natural_exemption_pending_status_never_counts_as_verified(
    pending_marker: str,
) -> None:
    parts = [
        marker if marker == pending_marker else f"{marker}已核"
        for marker in _EXEMPTION_MARKERS
    ]
    parts.insert(0, f"{pending_marker}未核")
    text = (
        "可选行动：已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认，"
        f"{'、'.join(parts)}后清退该 SKU。"
    )
    problems = H._natural_language_advice_problems(
        [text], executed=_margin_inventory_calls()
    )
    assert any(p.kind == "high_impact_preconditions" for p in problems)


def test_natural_exemption_not_applicable_and_negative_status_are_distinguished() -> None:
    base = "可选行动：已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认，"
    allowed = (
        base
        + "品牌必配不适用（已核）、重点客户指定已核、品类完整已核、"
        "新品<90天已核、无替代已核后清退 SKU-SYNTH。"
    )
    assert H._natural_language_advice_problems(
        [allowed], executed=_margin_inventory_calls(), grounds=_exemption_registry()
    ) == []
    rejected = allowed.replace("品牌必配不适用（已核）", "品牌必配不通过")
    assert any(
        p.kind == "high_impact_preconditions"
        for p in H._natural_language_advice_problems(
            [rejected], executed=_margin_inventory_calls()
        )
    )


_EXEMPTION_KEYS = (
    "brand_required",
    "key_account_required",
    "category_completeness",
    "new_sku_under_90_days",
    "no_substitute",
)


def _exemption_registry() -> Any:
    registry = _margin_inventory_registry(entity_dim="product", entity_key="SKU-SYNTH")
    fields = ",".join(f'"{key}_check":1' for key in _EXEMPTION_KEYS)
    fields += ',"hypothesis_brand_required_check":1'
    registry.register_projection(
        "run_growth_meta_diagnosis",
        '{"data":{' + fields + "}}",
        {**_EVIDENCE_ARGS, "dim_key": "sku", "dim_node": "SKU-SYNTH"},
    )
    return registry


def _exemption_checks(status: str = "verified") -> dict[str, Any]:
    return {
        key: {
            "status": status,
            "evidence_refs": [
                {"tool": "run_growth_meta_diagnosis", "json_path": f"$.data.{key}_check"}
            ],
        }
        for key in _EXEMPTION_KEYS
    }


def _clearance_claim(checks: dict[str, Any]) -> AdvisorClaim:
    return AdvisorClaim(
        text="可选行动：完成前置核验后经人工确认清退 SKU-SYNTH。",
        claim_kind="recommendation",
        evidence_refs=[
            {"tool": "get_company_overview", "json_path": "$.data.kpi.gross_margin_one_pct"},
            {
                "tool": "get_inventory_and_expiry_alerts",
                "json_path": "$.data.inventory_summary.on_hand_qty",
            },
        ],
        preconditions=_common_preconditions(),
        exemption_checks=checks,
    )


def test_structured_exemption_states_and_evidence_pass() -> None:
    checks = _exemption_checks()
    checks["brand_required"]["status"] = "not_applicable"
    assert H._validate_structured_claims(
        [_clearance_claim(checks)], _exemption_registry(), ()
    ) == []


@pytest.mark.parametrize("key", _EXEMPTION_KEYS)
@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_structured_exemption_pending_or_rejected_is_blocked(key: str, status: str) -> None:
    checks = _exemption_checks()
    checks[key]["status"] = status
    problems = H._validate_structured_claims(
        [_clearance_claim(checks)], _exemption_registry(), ()
    )
    assert any(p.problem_code == "missing_sku_clearance_exemption" for p in problems)


def test_structured_exemption_verified_status_requires_own_evidence() -> None:
    checks = _exemption_checks()
    checks["no_substitute"]["evidence_refs"] = []
    problems = H._validate_structured_claims(
        [_clearance_claim(checks)], _exemption_registry(), ()
    )
    assert any(p.problem_code == "missing_sku_clearance_evidence" for p in problems)


def _remote_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any],
    *,
    cfg: CloudAdvisorConfigRow | None = None,
    now_dt: datetime = NOW,
    seen_requests: list[httpx.Request] | None = None,
) -> tuple[M.ExpertMembershipView, list[httpx.Request]]:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    seen = seen_requests if seen_requests is not None else []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=body)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(
        M,
        "_make_pinned_client",
        lambda base, **_kwargs: (client, base.rstrip("/"), False, False),
    )
    view = M.activate_or_renew_expert_membership(
        tenant_id=TID,
        actor_user_id="u_boss",
        subscription_code="SYNTH-REMOTE-CODE-0001",
        mcp_base_url="https://expert.invalid",
        consent_accepted=True,
        config_dir=tmp_path,
        http_client=client,
        cfg=cfg,
        now_dt=now_dt,
    )
    return view, seen


def _remote_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "subscription_id": "sub_remote_synthetic",
        "plan_label": "合成远端会员",
        "not_before": "2026-01-01T00:00:00+08:00",
        "expires_at": "2028-12-31T23:59:59+08:00",
    }
    body.update(overrides)
    return body


def test_legacy_remote_whitelist_requires_explicit_eligibility_and_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view, seen = _remote_activation(
        tmp_path,
        monkeypatch,
        _remote_body(
            legacy_migration_eligible=True,
            tenant_id=TID,
            instance_id="inst_legacy_synthetic",
        ),
        cfg=_cfg(),
    )
    assert len(seen) == 1
    assert view.status == "active"
    assert view.activation_source == "legacy_migration"


def test_legacy_remote_plain_subscription_is_not_migration_whitelist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(CloudAdvisorError) as caught:
        _remote_activation(
            tmp_path,
            monkeypatch,
            _remote_body(tenant_id=TID, whitelist_eligible=False),
            cfg=_cfg(),
            seen_requests=seen,
        )
    assert caught.value.code == "signed_migration_required"
    assert len(seen) == 1


def test_remote_not_before_and_exact_expiry_are_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(CloudAdvisorError) as caught:
        _remote_activation(
            tmp_path,
            monkeypatch,
            _remote_body(
                not_before="2098-01-01T00:00:00+08:00",
                expires_at="2099-01-01T00:00:00+08:00",
            ),
        )
    assert caught.value.code == "subscription_not_yet_valid"


def test_membership_view_enforces_not_before_expiry_and_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(SH_TZ)
    expires = now + timedelta(days=2)
    view, _ = _remote_activation(
        tmp_path,
        monkeypatch,
        _remote_body(
            not_before=now.isoformat(timespec="seconds"),
            expires_at=expires.isoformat(timespec="seconds"),
        ),
        now_dt=now,
    )
    assert view.status == "active" and view.mcp_mounted is True
    early = M.resolve_expert_membership_view(
        tenant_id=TID,
        config_dir=tmp_path,
        now_dt=now - timedelta(seconds=1),
    )
    assert early.status == "inactive"
    assert early.status_reason == "not_yet_valid"
    assert early.mcp_mounted is False

    paused = M.set_expert_membership_enabled(
        tenant_id=TID, actor_user_id="u_boss", enabled=False, config_dir=tmp_path
    )
    assert paused.status == "active" and paused.mcp_mounted is False
    at_expiry = M.resolve_expert_membership_view(
        tenant_id=TID, config_dir=tmp_path, now_dt=expires
    )
    assert at_expiry.status == "expired"
    assert at_expiry.mcp_mounted is False


def test_membership_view_rejects_invalid_not_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _view, _seen = _remote_activation(tmp_path, monkeypatch, _remote_body())
    path = tmp_path / "byok" / f"{TID}_expert_membership.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["not_before"] = "broken-time"
    M._atomic_write_private_json(path, payload)
    view = M.resolve_expert_membership_view(
        tenant_id=TID, config_dir=tmp_path, now_dt=NOW
    )
    assert view.status == "inactive"
    assert view.status_reason == "invalid_not_before"
    assert view.mcp_mounted is False


def _concurrent_activate(
    ticket: str, tenant_id: str, config_dir: Path
) -> tuple[str, str]:
    try:
        view = M.activate_or_renew_expert_membership(
            tenant_id=tenant_id,
            actor_user_id="u_boss",
            subscription_code=ticket,
            mcp_base_url="",
            consent_accepted=True,
            config_dir=config_dir,
            now_dt=NOW,
        )
        return "ok", view.status
    except CloudAdvisorError as exc:
        return "error", exc.code


def test_same_ticket_concurrent_activation_is_idempotent_not_replay(
    tmp_path: Path,
    signing_key: Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket = _signed_ticket(signing_key)
    original_write = M._atomic_write_private_json

    def _slow_write(path: Path, payload: Any) -> None:
        time.sleep(0.05)
        original_write(path, payload)

    monkeypatch.setattr(M, "_atomic_write_private_json", _slow_write)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _index: _concurrent_activate(ticket, TID, tmp_path), range(4))
        )
    assert results == [("ok", "active")] * 4


def test_same_subscription_different_tickets_cross_tenant_concurrent_has_one_owner(
    tmp_path: Path,
    signing_key: Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_tid = "t_other"
    ticket_a = _signed_ticket(signing_key, tenant_id=TID)
    ticket_b = _signed_ticket(
        signing_key,
        tenant_id=other_tid,
        expires_at="2028-01-01T00:00:00+08:00",
    )
    barrier = threading.Barrier(2)
    original_exists = Path.exists

    def _synchronized_exists(path: Path) -> bool:
        result = original_exists(path)
        if path.suffix == ".json" and path.parent.name == "expert_membership_redemptions":
            with contextlib.suppress(threading.BrokenBarrierError):
                barrier.wait(timeout=0.2)
        return result

    monkeypatch.setattr(Path, "exists", _synchronized_exists)
    with ThreadPoolExecutor(max_workers=2) as pool:
        future_a = pool.submit(_concurrent_activate, ticket_a, TID, tmp_path)
        future_b = pool.submit(_concurrent_activate, ticket_b, other_tid, tmp_path)
        results = [future_a.result(), future_b.result()]
    assert sorted(result[0] for result in results) == ["error", "ok"]
    assert [result[1] for result in results if result[0] == "error"] == [
        "subscription_replay"
    ]


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        ("fact", "建议立即停供该客户。"),
        ("hypothesis", "建议立即清退该 SKU。"),
        ("derived_scenario", "建议立即停供该客户。"),
    ],
)
def test_non_recommendation_claim_cannot_bypass_high_impact_guard(
    kind: str, text: str
) -> None:
    claim = AdvisorClaim(text=text, claim_kind=kind, evidence_refs=[])
    problems = H._validate_structured_claims([claim], _margin_inventory_registry(), ())
    assert any(p.problem_code == "high_impact_claim_kind" for p in problems)


def _field_fact() -> dict[str, Any]:
    return {
        "fact_text": "合成现场确认折扣执行方式",
        "source_ref": "kb_fact:synthetic-rebate-field",
        "entity_dim": "company",
        "entity_key": "company",
        "period_start": _EVIDENCE_ARGS["period_start"],
        "period_end": _EVIDENCE_ARGS["period_end"],
        "as_of": _EVIDENCE_ARGS["as_of_date"],
    }


def _field_ref(**overrides: Any) -> dict[str, Any]:
    ref: dict[str, Any] = {
        "tool": "run_growth_meta_diagnosis",
        "json_path": "$.company_customer_facts[0].fact_text",
        "metric_key": "fact_text",
        "entity_dim": "company",
        "entity_key": "company",
        "period_start": _EVIDENCE_ARGS["period_start"],
        "period_end": _EVIDENCE_ARGS["period_end"],
        "as_of": _EVIDENCE_ARGS["as_of_date"],
        "unit": "text",
        "evidence_domain": "ledger_fact",
    }
    ref.update(overrides)
    return ref


def test_exemption_same_evidence_cannot_be_reused_across_five_checks() -> None:
    checks = _exemption_checks()
    shared = checks["brand_required"]["evidence_refs"][0]
    for key in _EXEMPTION_KEYS:
        checks[key]["evidence_refs"] = [dict(shared)]
    problems = H._validate_structured_claims(
        [_clearance_claim(checks)], _exemption_registry(), ()
    )
    assert any(p.problem_code == "missing_sku_clearance_evidence" for p in problems)


def test_exemption_rejects_unrelated_metric_evidence() -> None:
    checks = _exemption_checks()
    checks["brand_required"]["evidence_refs"] = [
        {"tool": "get_company_overview", "json_path": "$.data.kpi.gross_margin_one_pct"}
    ]
    problems = H._validate_structured_claims(
        [_clearance_claim(checks)], _exemption_registry(), ()
    )
    assert any(p.problem_code == "missing_sku_clearance_evidence" for p in problems)


@pytest.mark.parametrize("status", ["verified", "not_applicable"])
def test_exemption_rejects_hypothesis_evidence(status: str) -> None:
    checks = _exemption_checks()
    checks["brand_required"]["status"] = status
    checks["brand_required"]["evidence_refs"] = [
        {
            "tool": "run_growth_meta_diagnosis",
            "json_path": "$.data.hypothesis_brand_required_check",
        }
    ]
    problems = H._validate_structured_claims(
        [_clearance_claim(checks)], _exemption_registry(), ()
    )
    assert any(p.problem_code == "missing_sku_clearance_evidence" for p in problems)


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock 专项")
def test_posix_membership_lock_has_bounded_wait_and_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(M, "_SUBSCRIPTION_LOCK_TIMEOUT_SECONDS", 0.05, raising=False)
    lock_path = tmp_path / "subscription.lock"
    holder = M._lock_subscription_file(lock_path)
    errors: list[CloudAdvisorError] = []

    def _compete() -> None:
        try:
            handle = M._lock_subscription_file(lock_path)
            handle.close()
        except CloudAdvisorError as exc:
            errors.append(exc)

    worker = threading.Thread(target=_compete)
    worker.start()
    try:
        worker.join(0.5)
        assert not worker.is_alive()
        assert len(errors) == 1
        assert errors[0].code == "membership_lock_timeout"
    finally:
        holder.close()
        worker.join(1)

    class _CancelledContext:
        def check(self) -> None:
            raise M._RequestCancelled()

    with pytest.raises(M._RequestCancelled):
        M._lock_subscription_file(lock_path, request_context=_CancelledContext())


def test_structured_configuration_negation_is_limited_to_its_own_clause() -> None:
    text = "目标未配置不代表账务异常；返利接口 missing，说明返利应收异常。"
    claim = AdvisorClaim(
        text=text,
        claim_kind="fact",
        evidence_refs=[
            {"tool": "get_company_overview", "json_path": "$.data.kpi.gross_margin_one_pct"}
        ],
    )
    problems = H._validate_structured_claims([claim], _margin_inventory_registry(), ())
    assert any(p.problem_code == "causal_claim_requires_field_evidence" for p in problems)


def test_hedged_hypothesis_without_refs_is_allowed_without_numbers() -> None:
    claim = AdvisorClaim(
        text="折扣政策可能制造退货，待核。",
        claim_kind="hypothesis",
        evidence_refs=[],
    )
    assert H._validate_structured_claims([claim], _margin_inventory_registry(), ()) == []


def test_hedged_hypothesis_with_knowledge_ref_keeps_numeric_evidence_check() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_fmcg_benchmark",
        '{"benchmark_return_rate_pct":0.6}',
        {},
    )
    claim = AdvisorClaim(
        text="行业退货率 0.6%，可能待验证。",
        claim_kind="hypothesis",
        evidence_refs=[
            {
                "tool": "expert_mcp_fmcg_benchmark",
                "json_path": "$.benchmark_return_rate_pct",
                "unit": "percent",
                "evidence_domain": "knowledge_reference",
            }
        ],
    )
    assert H._validate_structured_claims([claim], registry, ()) == []
    invalid = claim.model_copy(update={"text": "行业退货率 0.7%，可能待验证。"})
    assert any(
        p.problem_code == "ungrounded_claim_number"
        for p in H._validate_structured_claims([invalid], registry, ())
    )


def test_field_evidence_rejects_non_kb_fact_source() -> None:
    fact = _field_fact()
    fact["source_ref"] = "wx_original://not-a-company-field-fact"
    claim = AdvisorClaim(
        text="现场记录已核折扣政策本身在制造退货。",
        claim_kind="fact",
        evidence_refs=[_field_ref()],
    )
    executed = [("run_growth_meta_diagnosis", {"company_customer_facts": [fact]}, ())]
    problems = H._validate_structured_claims(
        [claim], _margin_inventory_registry(), (), executed=executed
    )
    assert any(p.problem_code == "causal_claim_requires_field_evidence" for p in problems)


def test_field_evidence_rejects_non_allowlisted_collection_path() -> None:
    claim = AdvisorClaim(
        text="现场记录已核折扣政策本身在制造退货。",
        claim_kind="fact",
        evidence_refs=[_field_ref(json_path="$.data.other_facts[0].fact_text")],
    )
    executed = [
        (
            "run_growth_meta_diagnosis",
            {"data": {"other_facts": [_field_fact()]}},
            (),
        )
    ]
    problems = H._validate_structured_claims(
        [claim], _margin_inventory_registry(), (), executed=executed
    )
    assert any(p.problem_code == "causal_claim_requires_field_evidence" for p in problems)


def test_mixed_hedged_and_certain_causal_hypothesis_without_refs_is_rejected() -> None:
    claim = AdvisorClaim(
        text="折扣政策可能制造退货；折扣政策本身在制造退货。",
        claim_kind="hypothesis",
        evidence_refs=[],
    )
    problems = H._validate_structured_claims([claim], _margin_inventory_registry(), ())
    assert any(p.problem_code == "causal_claim_requires_field_evidence" for p in problems)


def test_mixed_hedged_and_certain_causal_hypothesis_with_knowledge_ref_is_rejected() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_fmcg_benchmark",
        '{"benchmark_return_rate_pct":0.6}',
        {},
    )
    claim = AdvisorClaim(
        text="折扣政策可能制造退货；折扣政策本身在制造退货。",
        claim_kind="hypothesis",
        evidence_refs=[
            {
                "tool": "expert_mcp_fmcg_benchmark",
                "json_path": "$.benchmark_return_rate_pct",
                "evidence_domain": "knowledge_reference",
            }
        ],
    )
    problems = H._validate_structured_claims([claim], registry, ())
    assert any(p.problem_code == "causal_claim_requires_field_evidence" for p in problems)
