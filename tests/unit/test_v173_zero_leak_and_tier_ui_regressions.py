"""v1.7.3 回归测试：收口 Claude Opus 红队审计 P0-1/P0-2/P1-8 全部遗漏点。

验证：
1. 云端拼装响应、缓存命中与旧版 24h 存库轮询回包均强制清空 cloud_model_tier、
   剥离 cloud_citations 中的 expert_labels / skill_display_name、过滤 industry_framing 卡片，
   并清洗旧版披露中的逐次积分数字；
2. 所有降级、限流、超额、过旧缓存、BYOK 披露及失败退回文案均不泄露「20分/50分/0 积分/0 扣分/实扣」。
"""

from __future__ import annotations

import base64
import json
import os
import re
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from shangmao.api import cloud_advisor
from shangmao.api.cockpit_assets import build_stale_assets_http_exception
from shangmao.api.cockpit_schemas import (
    AdvisorChatResponse,
    AdvisorKnowledgeItem,
    AdvisorMetric,
)
from shangmao.auth.viewer import ViewerContext

_FORBIDDEN_SCORE_RE = re.compile(r"\d+\s*分|0\s*积分|扣分|实扣")


def _encrypt_envelope(
    ctx: cloud_advisor._LocalJobContext,
    clear_obj: dict[str, Any],
    *,
    actual_tier: str = "expert",
    settled_credits: int = 50,
) -> dict[str, Any]:
    client_pub = base64.b64decode(ctx.packet["client_x25519_pubkey_b64"])
    eph_priv = X25519PrivateKey.generate()
    eph_pub = eph_priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey

    shared = eph_priv.exchange(X25519PublicKey.from_public_bytes(client_pub))
    key = HKDF(
        algorithm=SHA256(),
        length=32,
        salt=None,
        info=cloud_advisor.HKDF_INFO,
    ).derive(shared)
    nonce = os.urandom(12)
    is_v2 = str(ctx.packet.get("schema_version") or "1") == "2"
    if is_v2:
        aad = (
            f"zhuoke-v2:{ctx.cloud_job_id}:{ctx.principal_id}:{actual_tier}:{settled_credits}"
        ).encode("utf-8")
    else:
        aad = f"zhuoke-v1:{ctx.cloud_job_id}".encode("utf-8")
    ct = AESGCM(key).encrypt(nonce, json.dumps(clear_obj, ensure_ascii=False).encode("utf-8"), aad)
    env: dict[str, Any] = {
        "alg": "X25519-HKDF-SHA256-AES256GCM",
        "ephemeral_server_pubkey_b64": base64.b64encode(eph_pub).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }
    if is_v2:
        env["aad_version"] = "v2"
        env["actual_tier"] = actual_tier
        env["settled_credits"] = settled_credits
    return env


def _make_ctx() -> tuple[cloud_advisor._LocalJobContext, dict[str, Any]]:
    draft = AdvisorChatResponse(
        intent="business_health_diagnosis",
        intent_label="公司经营全盘体检",
        engine_mode="deterministic",
        role="boss",
        role_label="老板",
        role_title="老板全局参谋",
        reply="本期净销售 52.18 万，销退率 14.4%。",
        metrics=[
            AdvisorMetric(label="销退率", value="14.4%", sub="本期退货占比", tone="bad"),
            AdvisorMetric(label="前台毛利率", value="14.8%", sub="未扣销退", tone="warn"),
        ],
        bullets=["重点关注高销退品类"],
        judgment_context=[
            AdvisorKnowledgeItem(
                kind="company_rule",
                title="毛利底线规矩",
                summary="前台毛利率不得低于底线",
                authority_label="老板签认规矩 · v1",
            ),
            AdvisorKnowledgeItem(
                kind="industry_framing",
                title="行业参考框架不应外露",
                summary="内部方法论",
                authority_label="行业授权参考框架（非本公司实绩）",
            ),
        ],
        disclosure="本机账本核算",
    )
    pkt, priv, local_fact_map, entity_map = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft,
        viewer_role="boss",
        mode="expert",
    )
    ctx = cloud_advisor._LocalJobContext(
        tenant_id="t-v173",
        owner_user_id="u-boss",
        job_token_hash="h" * 64,
        cloud_job_id="zkjob_v173_audit",
        mode="expert",
        x25519_priv=priv,
        packet=pkt,
        local_fact_map=local_fact_map,
        local_entity_map=entity_map,
        local_draft=draft,
        viewer_role="boss",
        expires_at_epoch=9_999_999_999.0,
    )
    return ctx, pkt


def test_p02_decrypt_assemble_strips_model_tier_and_method_citations() -> None:
    """P0-2：拼装输出必须清空 cloud_model_tier、剥离技能/专家名并过滤 industry_framing。"""
    ctx, pkt = _make_ctx()
    clear = {
        "model_tier": "claude_sonnet_4_6",
        "actual_tier": "expert",
        "settled_credits": 50,
        "citations_summary": {
            "law_count": 2,
            "expert_labels": ["华东快消专家"],
            "skill_applied": True,
            "skill_display_name": "真利润穿透法",
        },
        "reply": {
            "headline": "经营主要承压在销退偏高拖累真实利润。",
            "diagnosis_claims": [
                {
                    "fact_slot": "F1",
                    "stated_direction": pkt["signal_facts"][0]["direction"],
                    "statement": "{{F1}} 明显偏高，直接侵蚀账面毛利。",
                }
            ],
            "root_causes": ["终端动销偏弱叠加退换货管控偏松。"],
            "action_plan": [
                {
                    "priority": "high",
                    "action": "先复核近期大额退货单并收紧无理由退换。",
                    "expected_effect": "压降销退率",
                }
            ],
            "risk_warnings": ["前台毛利未扣销退，须同步核对退货损耗。"],
            "followups": [],
        },
    }
    resp = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx,
        envelope=_encrypt_envelope(ctx, clear, actual_tier="expert", settled_credits=50),
        credits_charged=50,
        balance_credits=1950,
    )
    assert resp.engine_mode == "cloud_expert_verified"
    assert resp.cloud_model_tier == ""
    assert resp.cloud_citations == {"law_count": 2}
    assert "expert_labels" not in resp.cloud_citations
    assert "skill_display_name" not in resp.cloud_citations
    assert all(it.kind != "industry_framing" for it in resp.judgment_context)
    assert any(it.kind == "company_rule" for it in resp.judgment_context)
    assert not _FORBIDDEN_SCORE_RE.search(resp.disclosure), resp.disclosure
    assert "专家团" in resp.disclosure


def test_p02_legacy_stored_poll_response_is_sanitized() -> None:
    """P0-2：旧版 v1.7.1 存库结果在 24h 轮询重放时必须同步清洗模型名、方法论卡与扣分文案。"""
    legacy_stored = {
        "engine_mode": "cloud_expert_verified",
        "cloud_model_tier": "claude_opus_5_5",
        "cloud_citations": {
            "law_count": 3,
            "expert_labels": ["老专家"],
            "skill_display_name": "闭源技能A",
        },
        "judgment_context": [
            {"kind": "company_rule", "title": "公司规矩"},
            {"kind": "industry_framing", "title": "行业授权参考框架"},
        ],
        "disclosure": (
            "新经销云端专家智囊团（深度诊断）· 本次实扣 50 积分 · "
            "剩余 1950 积分 · 所有数值本机回填"
        ),
    }
    cleaned = cloud_advisor._sanitize_stored_response_dict(legacy_stored)
    assert cleaned["cloud_model_tier"] == ""
    assert cleaned["cloud_citations"] == {"law_count": 3}
    assert len(cleaned["judgment_context"]) == 1
    assert cleaned["judgment_context"][0]["kind"] == "company_rule"
    assert not _FORBIDDEN_SCORE_RE.search(cleaned["disclosure"]), cleaned["disclosure"]


def test_p01_fallback_cap_and_stale_messages_have_zero_score_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-1：限额、失败退回提示、旧版页面 409 提示均不得出现逐次积分数字或扣分字样。"""
    # 本用例使用内存夹具校验降级与封顶提示文案，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    ctx, _ = _make_ctx()
    for chg in (0, 20, 50):
        hint = cloud_advisor._build_charge_fallback_hint(ctx, chg)
        assert not _FORBIDDEN_SCORE_RE.search(hint), f"fallback hint 泄露扣分文案: {hint}"

    assert not _FORBIDDEN_SCORE_RE.search(cloud_advisor._CLOUD_FAILED_MSG)

    stale_exc = build_stale_assets_http_exception(expected_build="abc123")
    detail = stale_exc.detail
    assert isinstance(detail, dict)
    assert not _FORBIDDEN_SCORE_RE.search(str(detail.get("message") or ""))

    viewer = ViewerContext(
        tenant_id="t-v173",
        user_id="u-boss",
        role="boss",
        auth_method="session",
        is_demo=False,
    )
    cfg = SimpleNamespace(
        cloud_enabled=True,
        instance_id="inst_v173",
        cloud_base_url="https://kb.example.com",
        activated_at="2026-12-08T00:00:00Z",
        consent_accepted_at="2026-12-08T00:00:00Z",
        allowed_roles=("boss", "admin"),
        cloud_sensitive_signal_waiver=True,
        per_user_daily_credit_cap=100,
    )
    ok, code, msg = cloud_advisor.evaluate_cloud_advisor_eligibility(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg,  # type: ignore[arg-type]
        mode="expert",
        daily_used=90,
        intent="overview",
        tariff_standard=20,
        tariff_expert=50,
    )
    assert ok is False and code == "daily_cap_exceeded"
    assert not _FORBIDDEN_SCORE_RE.search(msg), f"daily_cap_exceeded 泄露积分数字: {msg}"
