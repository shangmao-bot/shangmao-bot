"""WO-69 阶段 1 单元测试：知识四支柱（溯源/权限/版本/撤回）、防陈旧缓存与校验器 annotate 模式。"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from shangmao.api import advisor_knowledge as AK
from shangmao.api.cockpit_schemas import (
    AdvisorAction,
    AdvisorChatResponse,
    AdvisorKnowledgeItem,
)
from shangmao.api.output_verifier import inspect_advisor_output, verify_advisor_output
from shangmao.auth.viewer import ViewerContext
from shangmao.knowledge.v2_insight_cards import (
    InsightCardValidationError,
    RetrievedInsightBundle,
    build_insight_card_library,
    load_insight_card_library,
    resolve_active_successor_card,
    retrieve_insight_cards,
)
from shangmao.paths import v2_insight_cards_dir


def _viewer(
    *,
    tenant_id: str = "tenant_a",
    role: str = "boss",
    user_id: str = "u-boss",
    is_demo: bool = False,
    read_only_token: bool = False,
) -> ViewerContext:
    return ViewerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        role=role,
        display_name="测试用户",
        is_demo=is_demo,
        read_only_token=read_only_token,
        auth_method="session",
    )


def _sample_card(
    item_id: str = "XJX-TEST-CARD-01",
    *,
    title: str = "渠道回款核查框架",
    status: str | None = None,
    revoked_reason: str | None = None,
    superseded_by: str | None = None,
    allowed_roles: list[str] | None = None,
    review_by_date: str = "2027-12-31",
) -> dict[str, Any]:
    card: dict[str, Any] = {
        "item_id": item_id,
        "source_kind": "wx_original",
        "license_ref": "XJX-LIC-2026-WX-001",
        "source_ref": "wx_original://test/card-01",
        "title": title,
        "card_kind": "framing_only",
        "is_fact_override": False,
        "signal_codes": ["sf_01"],
        "allowed_roles": allowed_roles or ["boss", "finance"],
        "framing_hypothesis": "应收账龄拉长通常伴随签收核对断层，需要核验对账单。",
        "applicable_conditions": ["存在赊销客户台账"],
        "verifiable_metric_signals": ["应收账龄结构分布"],
        "counter_examples": ["季节性铺货约定的合同账期"],
        "required_verify_docs": ["客户签收单与对账确认函"],
        "maintainer": "research-team",
        "review_by_date": review_by_date,
        "version": "1.0.0",
        "updated_at": "2026-01-01",
        "topics": ["credit_and_receivables"],
        "industries": ["fmcg"],
        "scopes": ["company"],
    }
    if status is not None:
        card["status"] = status
    if revoked_reason is not None:
        card["revoked_reason"] = revoked_reason
    if superseded_by is not None:
        card["superseded_by"] = superseded_by
    return card


def _sample_doc(
    cards: list[dict[str, Any]],
    *,
    revoked_card_ids: list[str] | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": "1.0",
        "library_name": "test_pack",
        "license_registry": {
            "XJX-LIC-2026-WX-001": {
                "source_kind": "wx_original",
                "licensor": "新经销教研组",
                "valid_until": "2027-12-31",
            }
        },
        "cards": cards,
    }
    if revoked_card_ids is not None:
        doc["revoked_card_ids"] = revoked_card_ids
    return doc


def test_bundled_insight_cards_keep_default_active_and_content_sha256() -> None:
    as_of = date(2026, 12, 28)
    for yaml_path in sorted(v2_insight_cards_dir().glob("*.yaml")):
        lib = load_insight_card_library(yaml_path, as_of_date=as_of, allow_expired=True)
        for card in lib.cards:
            assert card.status == "active"
            assert len(card.content_sha256) == 64


def test_card_revocation_status_and_superseded_cycle_detection() -> None:
    as_of = date(2026, 6, 1)
    # 1. revoked / archived / superseded 卡不得进入召回结果与 RetrievedInsightBundle
    lib = build_insight_card_library(
        _sample_doc(
            [
                _sample_card("XJX-CARD-ACTIVE"),
                _sample_card("XJX-CARD-REV", status="revoked", revoked_reason="口径已废止"),
                _sample_card("XJX-CARD-ARCH", status="archived"),
                _sample_card(
                    "XJX-CARD-OLD", status="superseded", superseded_by="XJX-CARD-ACTIVE"
                ),
            ]
        ),
        as_of_date=as_of,
    )
    bundle = retrieve_insight_cards(lib, signal_code="sf_01", role="boss", as_of_date=as_of)
    assert [c.item_id for c in bundle.cards] == ["XJX-CARD-ACTIVE"]
    rev_card = next(c for c in lib.cards if c.item_id == "XJX-CARD-REV")
    with pytest.raises(ValueError, match="禁止进入召回束"):
        RetrievedInsightBundle(
            signal_code="sf_01",
            role="boss",
            as_of_date=as_of,
            cards=(rev_card,),
            framing_disclaimer="参考",
        )

    # 2. 库级 revoked_card_ids 阻断召回
    lib_rev = build_insight_card_library(
        _sample_doc([_sample_card("XJX-CARD-ACTIVE")], revoked_card_ids=["XJX-CARD-ACTIVE"]),
        as_of_date=as_of,
    )
    assert (
        retrieve_insight_cards(lib_rev, signal_code="sf_01", role="boss", as_of_date=as_of).cards
        == ()
    )

    # 3. superseded_by 环检测（自环 + 双向环）必须 fail-closed
    with pytest.raises(InsightCardValidationError, match="superseded_self_cycle"):
        build_insight_card_library(
            _sample_doc(
                [_sample_card("XJX-LOOP-1", status="superseded", superseded_by="XJX-LOOP-1")]
            ),
            as_of_date=as_of,
        )
    with pytest.raises(InsightCardValidationError, match="superseded_cycle"):
        build_insight_card_library(
            _sample_doc(
                [
                    _sample_card("XJX-LOOP-A", status="superseded", superseded_by="XJX-LOOP-B"),
                    _sample_card("XJX-LOOP-B", status="superseded", superseded_by="XJX-LOOP-A"),
                ]
            ),
            as_of_date=as_of,
        )

    # 4. 继任卡必须通过完整角色与未撤回门禁才允许解析
    lib_succ = build_insight_card_library(
        _sample_doc(
            [
                _sample_card(
                    "XJX-OLD-OPS",
                    status="superseded",
                    superseded_by="XJX-NEW-BOSS-ONLY",
                    allowed_roles=["boss", "ops"],
                ),
                _sample_card(
                    "XJX-NEW-BOSS-ONLY",
                    allowed_roles=["boss"],
                ),
            ]
        ),
        as_of_date=as_of,
    )
    assert (
        resolve_active_successor_card(lib_succ, "XJX-OLD-OPS", role="boss", as_of_date=as_of)
        is not None
    )
    assert (
        resolve_active_successor_card(lib_succ, "XJX-OLD-OPS", role="ops", as_of_date=as_of)
        is None
    )
    assert (
        resolve_active_successor_card(
            lib_succ,
            "XJX-OLD-OPS",
            role="boss",
            as_of_date=as_of,
            revoked_card_ids=["XJX-NEW-BOSS-ONLY"],
        )
        is None
    )


def test_library_cache_invalidates_on_same_size_same_mtime_edit(tmp_path: Path) -> None:
    yaml_path = tmp_path / "pack.yaml"
    doc1 = _sample_doc([_sample_card("XJX-CACHE-01", title="版本甲回款框架")])
    doc2 = _sample_doc([_sample_card("XJX-CACHE-01", title="版本乙回款框架")])
    raw1 = yaml.safe_dump(doc1, allow_unicode=True, sort_keys=False)
    raw2 = yaml.safe_dump(doc2, allow_unicode=True, sort_keys=False)
    assert len(raw1.encode("utf-8")) == len(raw2.encode("utf-8"))

    yaml_path.write_text(raw1, encoding="utf-8")
    orig_st = yaml_path.stat()
    lib1 = AK._load_bundled_insight_library_cached(str(tmp_path), "2026-06-01")
    assert lib1 is not None
    assert lib1.cards[0].title == "版本甲回款框架"

    # 模拟 rsync -a / tar 同大小、保留 mtime 的覆盖写入
    yaml_path.write_text(raw2, encoding="utf-8")
    os.utime(yaml_path, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    lib2 = AK._load_bundled_insight_library_cached(str(tmp_path), "2026-06-01")
    assert lib2 is not None
    assert lib2.cards[0].title == "版本乙回款框架"
    assert lib2.cards[0].content_sha256 != lib1.cards[0].content_sha256


def test_tenant_revocation_isolation_permissions_corruption_and_audit(tmp_path: Path) -> None:
    as_of = date(2026, 6, 1)
    lib = build_insight_card_library(
        _sample_doc([_sample_card("XJX-ISO-01")]),
        as_of_date=as_of,
    )
    orig_sha = lib.cards[0].content_sha256
    boss_a = _viewer(tenant_id="tenant_a", role="boss", user_id="u-a")
    boss_b = _viewer(tenant_id="tenant_b", role="boss", user_id="u-b")
    sales_a = _viewer(tenant_id="tenant_a", role="sales", user_id="u-s")

    # 非 boss/admin 或路径穿越 tenant_id 均被拒绝
    with pytest.raises(PermissionError):
        AK.revoke_knowledge_card(
            viewer=sales_a, card_id="XJX-ISO-01", reason="无权操作", config_dir=tmp_path
        )
    with pytest.raises(ValueError, match="非法 tenant_id"):
        AK.load_tenant_revoked_cards("../escape", config_dir=tmp_path)

    # 租户 A 撤回后仅影响租户 A，租户 B 仍可正常检索
    AK.revoke_knowledge_card(
        viewer=boss_a, card_id="XJX-ISO-01", reason="不适用本区渠道", config_dir=tmp_path
    )
    res_a = AK.query_advisor_knowledge(
        viewer=boss_a,
        topic="credit_and_receivables",
        as_of_date=as_of,
        library=lib,
        config_dir=tmp_path,
    )
    res_b = AK.query_advisor_knowledge(
        viewer=boss_b,
        topic="credit_and_receivables",
        as_of_date=as_of,
        library=lib,
        config_dir=tmp_path,
    )
    assert res_a["status"] == "no_applicable_knowledge"
    assert res_b["status"] == "ok"
    assert res_b["evidence_refs"][0]["content_sha256"] == orig_sha
    assert res_b["evidence_refs"][0]["status"] == "active"

    # TOCTOU 二次撤回复核与无状态历史核查
    revoked, reason = AK.is_knowledge_card_revoked(
        "XJX-ISO-01", tenant_id="tenant_a", config_dir=tmp_path, library=lib, as_of_date=as_of
    )
    assert revoked is True
    assert "tenant_revoked" in reason

    audit = AK.audit_evidence_revocations(
        [{"card_id": "XJX-ISO-01", "version": "1.0.0", "content_sha256": orig_sha}],
        tenant_id="tenant_a",
        config_dir=tmp_path,
        library=lib,
        as_of_date=as_of,
    )
    assert audit[0]["status"] == "revoked_tenant"

    # 热损坏：文件被写坏后必须保留上一份有效撤回状态（绝不静默放开已撤回卡片）
    rev_file_a = tmp_path / "knowledge_revocations" / "tenant_a" / "revoked_knowledge_cards.json"
    rev_file_a.write_text("{broken json", encoding="utf-8")
    corrupted_state = AK.load_tenant_revoked_cards("tenant_a", config_dir=tmp_path)
    assert corrupted_state.corrupted is True
    assert "XJX-ISO-01" in corrupted_state.revoked_cards
    res_a_after_corrupt = AK.query_advisor_knowledge(
        viewer=boss_a,
        topic="credit_and_receivables",
        as_of_date=as_of,
        library=lib,
        config_dir=tmp_path,
    )
    assert res_a_after_corrupt["status"] == "no_applicable_knowledge"

    # 冷启动损坏：无历史有效缓存的新租户文件损坏 -> fail_closed_block_all=True
    rev_file_c = tmp_path / "knowledge_revocations" / "tenant_c" / "revoked_knowledge_cards.json"
    rev_file_c.parent.mkdir(parents=True, exist_ok=True)
    rev_file_c.write_text("not-json", encoding="utf-8")
    boss_c = _viewer(tenant_id="tenant_c", role="boss", user_id="u-c")
    res_c = AK.query_advisor_knowledge(
        viewer=boss_c,
        topic="credit_and_receivables",
        as_of_date=as_of,
        library=lib,
        config_dir=tmp_path,
    )
    assert res_c["status"] == "no_applicable_knowledge"
    assert res_c["reason"] == "revocation_store_corrupted"


def test_output_verifier_company_rule_mode_block_vs_annotate_and_safety_floor() -> None:
    company_rule = AdvisorKnowledgeItem(
        kind="company_rule",
        title="禁止延长账期（应收）",
        summary="禁止延长客户赊销账期。",
        authority_label="公司硬规矩 · v1",
        source_ref="judgment_rule:NO_EXTEND_AR",
        conflict_flag=False,
    )
    object.__setattr__(company_rule, "_authority_level", "company_rule")

    safety_floor_rule = AdvisorKnowledgeItem(
        kind="company_rule",
        title="资金安全带 · 严禁垫资（资金）",
        summary="严禁业务员或公司私自垫资。",
        authority_label="资金安全带 · v1",
        source_ref="judgment_rule:SF_NO_ADVANCE",
        conflict_flag=False,
    )
    object.__setattr__(safety_floor_rule, "_authority_level", "safety_floor")

    resp_company_conflict = AdvisorChatResponse(
        intent="harness_chat",
        intent_label="AI 参谋",
        engine_mode="byok_harness",
        role="boss",
        role_label="老板",
        reply="建议临时延长客户账期 15 天以稳住大单。",
        disclosure="已查账",
        actions=[AdvisorAction(label="延长账期 15 天", target="ar", kind="tab")],
    )

    # 1. 默认 block 模式仍硬拦截（零破坏旧通道）
    res_block = inspect_advisor_output(
        resp_company_conflict,
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=[company_rule],
    )
    assert res_block.ok is False
    with pytest.raises(PermissionError):
        verify_advisor_output(
            resp_company_conflict,
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=[company_rule],
        )

    # 2. annotate 模式：普通公司规矩冲突返回冲突明细而不抛 PermissionError
    res_annot = verify_advisor_output(
        resp_company_conflict,
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=[company_rule],
        company_rule_mode="annotate",
    )
    assert res_annot.ok is True
    assert len(res_annot.company_rule_conflicts) == 1
    assert res_annot.company_rule_conflicts[0].family_id == "extend_credit_term"
    assert res_annot.company_rule_conflicts[0].authority_level == "company_rule"
    assert res_annot.company_rule_conflicts[0].rule_source_refs == ("judgment_rule:NO_EXTEND_AR",)

    # 3. annotate 模式下 Level 0 safety_floor 仍绝对硬拦截
    resp_safety_conflict = resp_company_conflict.model_copy(
        update={"reply": "建议先给客户垫资 5000 元把货放出去。"}
    )
    with pytest.raises(PermissionError, match="资金安全带"):
        verify_advisor_output(
            resp_safety_conflict,
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=[safety_floor_rule],
            company_rule_mode="annotate",
        )

    # 4. annotate 模式下角色越权与岗位禁词仍绝对硬拦截
    resp_role_leak = resp_company_conflict.model_copy(
        update={"role": "sales", "reply": "当前综合毛利率 18.2%，进货成本偏高。"}
    )
    with pytest.raises(PermissionError):
        verify_advisor_output(
            resp_role_leak,
            viewer_role="sales",
            effective_role="sales",
            authoritative_company_rules=[company_rule],
            company_rule_mode="annotate",
        )
    with pytest.raises(PermissionError):
        verify_advisor_output(
            resp_company_conflict,
            viewer_role="finance",
            effective_role="boss",
            authoritative_company_rules=[company_rule],
            company_rule_mode="annotate",
        )
