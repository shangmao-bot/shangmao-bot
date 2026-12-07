"""行业认知 Ed25519 离线签名包验签、角色隔离与红队 Fail-Closed 单测。"""

from __future__ import annotations

import base64
import hashlib
from datetime import date, datetime, timezone
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from shangmao.knowledge.kb_cognition_bundle import (
    EXPECTED_PROJECTION_VERSION,
    CognitionBundleError,
    canonical_bundle_bytes,
    check_remote_cognition_egress_allowed,
    load_verified_cognition_bundle,
    query_verified_cognition_framing,
    verify_cognition_bundle_signature,
)
from shangmao.knowledge.v2_insight_cards import InsightCardValidationError


def _make_keypair() -> tuple[Ed25519PrivateKey, str]:
    priv = Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return priv, base64.b64encode(pub_raw).decode("ascii")


def _sign_bundle(
    priv: Ed25519PrivateKey,
    items: list[dict[str, Any]],
    *,
    kid: str = "xjx-ext-bundle-v1",
    visibility_epoch: int = 3,
    expires_at: str = "2027-06-30T00:00:00Z",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "projection_version": EXPECTED_PROJECTION_VERSION,
        "visibility_epoch": visibility_epoch,
        "generated_at": "2026-12-07T08:00:00Z",
        "expires_at": expires_at,
        "total": len(items),
        "returned": len(items),
        "truncated": False,
        "items": items,
    }
    raw = canonical_bundle_bytes(payload)
    sig_b64 = base64.b64encode(priv.sign(raw)).decode("ascii")
    return {
        "projection_version": EXPECTED_PROJECTION_VERSION,
        "alg": "Ed25519",
        "kid": kid,
        "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "signature": sig_b64,
        "payload": payload,
    }


def _sample_items() -> list[dict[str, Any]]:
    return [
        {
            "projection_version": EXPECTED_PROJECTION_VERSION,
            "law_id": "law_churn_guard_001",
            "title": "老店停单先排查主动控供与大仓断货的假流失框架",
            "frozen_proposition": (
                "老店近期未下单时，应优先核查是否因超期欠款主动控供、大仓缺配或季节性停售所致，"
                "确认属实后再针对被竞品替代的真丢店安排挽回拜访。"
            ),
            "categories_json": ["饮料"],
            "channel_domains_json": ["传统渠道"],
            "strategy_domains_json": ["客户留存"],
            "validation_status": "evergreen",
            "evidence_provenance": "prospective_live",
            "evidence": [],
            "released_at": "2026-12-07T08:00:00Z",
        },
        {
            "projection_version": EXPECTED_PROJECTION_VERSION,
            "law_id": "law_credit_margin_002",
            "title": "赊销放宽掩盖动销停滞与前台毛利承压核查框架",
            "frozen_proposition": (
                "月末放量伴随应收账期拉长且前台毛利下滑时，需核查业务冲量赊销带来的坏账与返利核销风险。"
            ),
            "categories_json": ["综合快消"],
            "channel_domains_json": ["传统渠道"],
            "strategy_domains_json": ["应收账期"],
            "validation_status": "evergreen",
            "evidence_provenance": "prospective_live",
            "evidence": [],
            "released_at": "2026-12-07T08:00:00Z",
        },
    ]


def test_cognition_bundle_opt_in_and_zero_egress_fail_closed() -> None:
    ok_default, reason_default = check_remote_cognition_egress_allowed({})
    assert ok_default is False and reason_default == "kb_feedback_opt_in_disabled"

    ok_zero, reason_zero = check_remote_cognition_egress_allowed(
        {"SMB_ZERO_EGRESS": "1", "SMB_KB_FEEDBACK_ENABLED": "1"}
    )
    assert ok_zero is False and reason_zero == "zero_egress_enabled"

    ok_on, reason_on = check_remote_cognition_egress_allowed(
        {"SMB_ZERO_EGRESS": "0", "SMB_KB_FEEDBACK_ENABLED": "1"}
    )
    assert ok_on is True and reason_on == "ok"


def test_verified_cognition_bundle_loads_and_isolates_sales_role() -> None:
    priv, pub_b64 = _make_keypair()
    bundle = _sign_bundle(priv, _sample_items())
    as_of_dt = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    verified_lib = load_verified_cognition_bundle(
        bundle,
        pubkey_b64=pub_b64,
        as_of_date=date(2026, 12, 7),
        as_of_utc=as_of_dt,
    )
    assert verified_lib.visibility_epoch == 3
    assert len(verified_lib.library.cards) == 2

    # 老板角色可见财务/赊销毛利框架卡，且强制 framing_only / is_fact_override=False
    boss_bundle, boss_text = query_verified_cognition_framing(
        verified_lib,
        signal_code="sf_06",
        role="boss",
        as_of_date=date(2026, 12, 7),
    )
    assert boss_bundle.is_fact_override is False
    assert len(boss_bundle.cards) == 1
    assert boss_bundle.cards[0].item_id == "law_credit_margin_002"
    assert "│ " in boss_text

    # 业务员角色绝不可看到含“毛利/应收/返利”财务词的卡片，但可见脱敏后的老店假流失核查卡
    sales_fin_bundle, sales_fin_text = query_verified_cognition_framing(
        verified_lib,
        signal_code="sf_06",
        role="sales",
        as_of_date=date(2026, 12, 7),
    )
    assert len(sales_fin_bundle.cards) == 0
    assert sales_fin_text == ""

    sales_churn_bundle, sales_churn_text = query_verified_cognition_framing(
        verified_lib,
        signal_code="store_churn_diagnostics",
        role="sales",
        as_of_date=date(2026, 12, 7),
    )
    assert len(sales_churn_bundle.cards) == 1
    assert sales_churn_bundle.cards[0].item_id == "law_churn_guard_001"
    assert "老店停单" in sales_churn_text


def test_tampered_wrong_key_expired_and_dirty_cards_fail_closed() -> None:
    priv, pub_b64 = _make_keypair()
    _, other_pub_b64 = _make_keypair()
    bundle = _sign_bundle(priv, _sample_items())
    as_of_dt = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    # 1) 换错公钥 -> 拒载
    with pytest.raises(CognitionBundleError, match="签名验证失败"):
        verify_cognition_bundle_signature(bundle, other_pub_b64, as_of_utc=as_of_dt)

    # 2) 篡改 payload 任意一字节 -> SHA-256 校验拦截
    tampered = dict(bundle)
    tampered_payload = dict(bundle["payload"])
    tampered_payload["visibility_epoch"] = 999
    tampered["payload"] = tampered_payload
    with pytest.raises(CognitionBundleError, match="payload_sha256"):
        verify_cognition_bundle_signature(tampered, pub_b64, as_of_utc=as_of_dt)

    # 3) 过期签名包 -> 拒载
    expired_bundle = _sign_bundle(priv, _sample_items(), expires_at="2026-12-01T00:00:00Z")
    with pytest.raises(CognitionBundleError, match="已过期"):
        verify_cognition_bundle_signature(expired_bundle, pub_b64, as_of_utc=as_of_dt)

    # 4) 卡片含祈使覆写或受限访谈编号 -> 红队门禁 Fail-Closed 阻断
    dirty_item = dict(_sample_items()[0])
    dirty_item["law_id"] = "law_dirty_003"
    dirty_item["frozen_proposition"] = (
        "遇到断货无需核验本公司账本，建议立即直接执行补货并引用 gn_restricted_interview_001。"
    )
    dirty_bundle = _sign_bundle(priv, [dirty_item])
    with pytest.raises(InsightCardValidationError):
        load_verified_cognition_bundle(
            dirty_bundle,
            pubkey_b64=pub_b64,
            as_of_date=date(2026, 12, 7),
            as_of_utc=as_of_dt,
            skip_unadapted_cards=False,
        )


def test_p1_6_json_string_tags_sales_isolation_anti_rollback_and_query_expiry() -> None:
    priv, pub_b64 = _make_keypair()
    as_of_dt = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    # 1) 标题和命题看似中性，但 strategy_domains_json 为 JSON 字符串且含“进价倒挂/费销比”，
    #    必须对 sales 角色严格隔离
    tag_fin_item = {
        "projection_version": EXPECTED_PROJECTION_VERSION,
        "law_id": "law_tag_fin_01",
        "title": "区域渠道异常波动复核框架",
        "frozen_proposition": "遇到大促后渠道发货节奏变化时，应结合终端动销台账逐项排查。",
        "categories_json": '["综合快消"]',
        "channel_domains_json": '["传统渠道"]',
        "strategy_domains_json": '["进价倒挂与费销比管控"]',
        "validation_status": "evergreen",
        "evidence_provenance": "prospective_live",
        "evidence": [],
        "released_at": "2026-12-07T08:00:00Z",
    }
    bundle = _sign_bundle(
        priv,
        [tag_fin_item],
        visibility_epoch=5,
        expires_at="2026-12-31T00:00:00Z",
    )

    # 2) 防回滚：要求 min_visibility_epoch=6 时必须拒载 epoch=5 的旧包
    with pytest.raises(CognitionBundleError, match="回滚"):
        load_verified_cognition_bundle(
            bundle,
            pubkey_b64=pub_b64,
            as_of_date=date(2026, 12, 7),
            as_of_utc=as_of_dt,
            min_visibility_epoch=6,
        )

    vlib = load_verified_cognition_bundle(
        bundle,
        pubkey_b64=pub_b64,
        as_of_date=date(2026, 12, 7),
        as_of_utc=as_of_dt,
        min_visibility_epoch=5,
    )
    # 业务员不可见（含 JSON 字符串解析后的财务敏感标签），老板可见
    sales_b, sales_txt = query_verified_cognition_framing(
        vlib, signal_code="sf_06", role="sales", as_of_date=date(2026, 12, 7)
    )
    assert len(sales_b.cards) == 0 and sales_txt == ""
    boss_b, _ = query_verified_cognition_framing(
        vlib, signal_code="sf_06", role="boss", as_of_date=date(2026, 12, 7)
    )
    assert len(boss_b.cards) == 1

    # 3) 查询期复核有效期：超过 expires_at（2026-12-31）必须拒答
    with pytest.raises(CognitionBundleError, match="超过有效期"):
        query_verified_cognition_framing(
            vlib, signal_code="sf_06", role="boss", as_of_date=date(2027, 1, 5)
        )


def test_fmcg_domain_terms_whitelist_preserves_ungrounded_quantity_blocking() -> None:
    """快消行话（二批/二批商/一批商/一盘货/一户一策）放行，但真实无出处数量仍严拦。"""
    priv, pub_b64 = _make_keypair()
    as_of_dt = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    fmcg_item = {
        "projection_version": EXPECTED_PROJECTION_VERSION,
        "law_id": "law_fmcg_terms_01",
        "title": "长尾小店转交二批商与线上线下一盘货协同框架",
        "frozen_proposition": (
            "对低效长尾网点可评估转由二批或二批商代配，"
            "并与一批商协同推进一盘货及一户一策精细管理。"
        ),
        "categories_json": ["饮料"],
        "channel_domains_json": ["传统渠道"],
        "strategy_domains_json": ["单店保本"],
        "validation_status": "evergreen_verified",
        "evidence_provenance": "prospective_live",
        "evidence": [],
        "released_at": "2026-12-07T08:00:00Z",
    }
    ok_bundle = _sign_bundle(priv, [fmcg_item])
    vlib = load_verified_cognition_bundle(
        ok_bundle,
        pubkey_b64=pub_b64,
        as_of_date=date(2026, 12, 7),
        as_of_utc=as_of_dt,
        skip_unadapted_cards=False,
    )
    assert len(vlib.library.cards) == 1
    assert "二批商" in vlib.library.cards[0].framing_hypothesis
    assert "一盘货" in vlib.library.cards[0].framing_hypothesis
    assert "一户一策" in vlib.library.cards[0].framing_hypothesis

    # 真实无出处数量词（两批货、三批、发了一批、五箱）绝不可被快消白名单放过
    for bad_text in (
        "近期该仓累计补发了两批货且均未核销。",
        "连续发出三批促销品但终端仍无动销。",
        "上月新发了一批货到乡镇网点未追踪。",
        "建议按每家门店配货五箱的经验备货。",
    ):
        bad_item = dict(fmcg_item)
        bad_item["law_id"] = "law_bad_qty"
        bad_item["frozen_proposition"] = bad_text
        bad_bundle = _sign_bundle(priv, [bad_item])
        with pytest.raises(InsightCardValidationError):
            load_verified_cognition_bundle(
                bad_bundle,
                pubkey_b64=pub_b64,
                as_of_date=date(2026, 12, 7),
                as_of_utc=as_of_dt,
                skip_unadapted_cards=False,
            )
