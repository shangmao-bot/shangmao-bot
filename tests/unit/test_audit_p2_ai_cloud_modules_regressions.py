"""Phase 2 审计回归单测（CA-02..25, AL-10, AL-23）。"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import subprocess
from ipaddress import ip_address
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorKnowledgeItem, AdvisorMetric
from shangmao.modules import composer
from shangmao.remote_brain.anonymizer import (
    RemoteBrainEgressError,
    RemoteBrainResponseError,
    SessionAnonMap,
    _as_int,
    validate_remote_brain_outbound,
    verify_and_render_diagnosis_response,
    verify_and_render_outlet_response,
)
from shangmao.remote_brain.client import (
    RemoteBrainClient,
    RemoteBrainCredentials,
    RemoteBrainOfflineError,
    ensure_local_ed25519_keypair,
)

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_STATIC_COCKPIT = _REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"


def _boss_viewer() -> ViewerContext:
    return ViewerContext(
        tenant_id="t_p2_unit",
        user_id="boss_p2",
        role="boss",
        auth_method="session",
        is_demo=False,
    )


def _sample_draft(*, with_expense: bool = False) -> AdvisorChatResponse:
    metrics = [
        AdvisorMetric(label="期间净销售额", value="52.18万", sub="环比 -8.3%", tone="bad"),
        AdvisorMetric(label="前台毛利率", value="14.8%", sub="按退货前口径", tone="warn"),
    ]
    if with_expense:
        metrics.append(
            AdvisorMetric(label="期间费用", value="4.10万", sub="费销比 10.3%", tone="warn")
        )
    return AdvisorChatResponse(
        intent="business_health_diagnosis",
        intent_label="公司经营全盘体检",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        role_ontology_id="boss",
        role_title="老板全局参谋",
        reply="本机已完成多维经营体检。",
        metrics=metrics,
        bullets=["重点关注【城东宏达连锁测试店】回款与动销情况。"],
        disclosure="本机账本直查（2026-11-01 ~ 2026-12-01）",
    )


def _encrypt_reply_v1(pub_b64: str, clear_obj: dict[str, Any], job_id: str) -> dict[str, Any]:
    srv_priv = X25519PrivateKey.generate()
    c_pub = X25519PublicKey.from_public_bytes(base64.b64decode(pub_b64))
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=cloud_advisor.HKDF_INFO,
    ).derive(srv_priv.exchange(c_pub))
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(
        nonce,
        json.dumps(clear_obj, ensure_ascii=False).encode("utf-8"),
        f"zhuoke-v1:{job_id}".encode(),
    )
    return {
        "aad_version": "v1",
        "ephemeral_server_pubkey_b64": base64.b64encode(
            srv_priv.public_key().public_bytes_raw()
        ).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }


def test_ca02_expense_sales_ratio_split_and_clean_prefix_fill() -> None:
    """CA-02: 期间费用/费销比不再误标返利覆盖率，回填也不再拼返利覆盖率病句。"""
    draft = _sample_draft(with_expense=True)
    m_exp = AdvisorMetric(label="期间费用", value="4.10万", sub="费销比 10.3%", tone="warn")
    mcode = cloud_advisor._metric_label_to_code(m_exp.label, value=m_exp.value, sub=m_exp.sub)
    assert mcode == "expense_sales_ratio"
    assert mcode in cloud_advisor._NEGATIVE_RISK_METRICS
    assert cloud_advisor._infer_metric_signal(m_exp, mcode) == ("neutral", "normal")
    assert cloud_advisor._metric_label_to_code("返利覆盖率", value="42%") == "rebate_coverage_ratio"

    pkt, x_priv, lfm, lem = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft, viewer_role="boss", mode="expert"
    )
    # 当下的配套服务未开放费销比，严禁当作其他指标外发。仍复查旧任务的本地回填。
    assert all(
        f["metric_code"] not in {"expense_sales_ratio", "rebate_coverage_ratio"}
        for f in pkt["signal_facts"]
    )
    exp_slot = "F3"
    pkt["signal_facts"].append(
        {"slot": exp_slot, "metric_code": mcode, "direction": "up", "magnitude_band": "moderate"}
    )
    lfm[exp_slot] = cloud_advisor._format_clean_local_fact(m_exp)
    ctx = cloud_advisor._LocalJobContext(
        tenant_id="t_p2_unit",
        owner_user_id="boss_p2",
        job_token_hash="h_ca02",
        cloud_job_id="job_ca02",
        mode="expert",
        x25519_priv=x_priv,
        packet=pkt,
        local_fact_map=lfm,
        local_entity_map=lem,
        local_draft=draft,
        viewer_role="boss",
        expires_at_epoch=9_999_999_999.0,
    )
    clear = {
        "actual_tier": "expert",
        "settled_credits": 50,
        "reply": {
            "headline": f"经营排查完成，返利覆盖率 {{{{{exp_slot}}}}} 偏高需控费。",
            "diagnosis_claims": [
                {
                    "fact_slot": exp_slot,
                    "stated_direction": "up",
                    "statement": f"费用支出指标费销比：{{{{{exp_slot}}}}} 需要压降。",
                }
            ],
            "root_causes": [],
            "action_plan": [],
            "risk_warnings": [],
            "followups": [],
        },
    }
    resp = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx,
        envelope=_encrypt_reply_v1(pkt["client_x25519_pubkey_b64"], clear, "job_ca02"),
        credits_charged=50,
        balance_credits=950,
    )
    assert resp.engine_mode == "cloud_expert_verified"
    assert "返利覆盖率 期间费用" not in resp.reply
    assert "返利覆盖率期间费用" not in resp.reply
    assert "费销比：期间费用" not in resp.reply
    assert "期间费用 4.10万" in resp.reply


def test_ca03_ca05_ca21_cloud_defense_validator_and_regressions() -> None:
    """CA-03/05/21 & AL-10: 复检 followups 含数字、裸代号、空格大小写占位符、Cf、常量错类型。"""
    draft = _sample_draft()
    pkt, x_priv, lfm, lem = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft, viewer_role="boss", mode="expert"
    )
    ctx = cloud_advisor._LocalJobContext(
        tenant_id="t_p2_unit",
        owner_user_id="boss_p2",
        job_token_hash="h_ca03",
        cloud_job_id="job_ca03",
        mode="expert",
        x25519_priv=x_priv,
        packet=pkt,
        local_fact_map=lfm,
        local_entity_map=lem,
        local_draft=draft,
        viewer_role="boss",
        expires_at_epoch=9_999_999_999.0,
    )

    # 1) followups 编造数字 -> 必须被复检拦下退回 local_draft
    bad_followup = {
        "actual_tier": "expert",
        "settled_credits": 50,
        "reply": {
            "headline": "重点跟进核心门店。",
            "diagnosis_claims": [],
            "root_causes": [],
            "action_plan": [],
            "risk_warnings": [],
            "followups": [{"label": "排查暴跌99%的500万大户", "followup_focus": "store_drilldown"}],
        },
    }
    res_fu = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx,
        envelope=_encrypt_reply_v1(pkt["client_x25519_pubkey_b64"], bad_followup, "job_ca03"),
        credits_charged=50,
        balance_credits=950,
    )
    assert res_fu.engine_mode == "deterministic"
    assert not any("500万" in s.label for s in res_fu.suggestions)

    # 2) 裸代号 / 带空格占位符 / 小写占位符 / Cf 零宽字符 / 错误 constants 结构 -> 全部拦断
    allowed_ph = set(lfm.keys()) | set(lem.keys())
    assert (
        cloud_advisor._validate_cloud_or_byok_prose(["盯住 STORE_A 与 CAT_B"], allowed_ph) is False
    )
    assert cloud_advisor._validate_cloud_or_byok_prose(["对比 F1 趋势"], allowed_ph) is False
    assert cloud_advisor._validate_cloud_or_byok_prose(["核对 {{ F1 }} 变化"], allowed_ph) is False
    assert cloud_advisor._validate_cloud_or_byok_prose(["跟进 {{store_a}}"], allowed_ph) is False
    assert cloud_advisor._validate_cloud_or_byok_prose(["亏损 1\u200b00 元"], allowed_ph) is False
    assert cloud_advisor._validate_cloud_or_byok_prose(["成交五成"], allowed_ph) is False

    # 3) 9 组高频合规快消行业惯用语与编码（重点成交/一户一策/B2B/1. 先回访）必须 100% 放行
    idiom_prose = (
        "建议一户一策推进，一成不变不可取，千万不要盲目降价，重点成交这一块一周内落实。\n"
        "1. 先回访 B2B 与 A1 渠道，服务千家万户与每一家老店 ⚠️✅️。"
    )
    assert cloud_advisor._validate_cloud_or_byok_prose([idiom_prose], allowed_ph) is True

    # 4) signed_method_constants 值为非 dict 或整体为 list -> 安全退回 local_draft
    bad_const = {
        "actual_tier": "expert",
        "settled_credits": 50,
        "signed_method_constants": {"MC_BENCH": "行业均值"},
        "reply": {
            "headline": "对标 {{MC_BENCH}} 调整结构。",
            "diagnosis_claims": [],
            "root_causes": [],
            "action_plan": [],
            "risk_warnings": [],
            "followups": [],
        },
    }
    res_const = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx,
        envelope=_encrypt_reply_v1(pkt["client_x25519_pubkey_b64"], bad_const, "job_ca03"),
        credits_charged=50,
        balance_credits=950,
    )
    assert res_const.engine_mode == "deterministic"
    assert "对标  调整结构" not in res_const.reply

    # 5) InvalidTag 从 _decrypt_and_assemble_reply 直接上抛给 direct callers（poll 路由转 failed）
    tampered = _encrypt_reply_v1(pkt["client_x25519_pubkey_b64"], bad_const, "job_other_id")
    with pytest.raises(InvalidTag):
        cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx, envelope=tampered, credits_charged=50, balance_credits=950
        )


def test_ca04_zero_egress_env_variants_unified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CA-04: SMB_ZERO_EGRESS 的 true/yes/on/' 1 ' 在 composer 与 ai_advisor 统一阻断出网。"""
    for val in ("1", " 1 ", "true", "TRUE", "yes", "on", "ON"):
        monkeypatch.setenv("SMB_ZERO_EGRESS", val)
        assert ai_advisor._zero_egress_active() is True
        blocked, notice = composer._resolve_zero_egress_policy("t_z", config_dir=tmp_path)
        assert blocked is True
        assert notice
        ctx = composer.PreparedComposeContext(
            prompt="看看销量",
            clarifications={},
            base_spec=None,
            prefer_offline=False,
            sanitization=composer.SanitizationResult(redacted_text="看看销量"),
            egress_blocked=False,
        )
        res = composer.run_compose_llm_no_db(ctx, _boss_viewer())
        assert res.use_offline_fallback is True

    monkeypatch.setenv("SMB_ZERO_EGRESS", "0")
    assert ai_advisor._zero_egress_active() is False


def test_ca06_ca18_al10_byok_resilience_ollama_freeform_and_disclosure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CA-06/18 & AL-10: BYOK 容错、披露原因、Ollama 自由文本且禁数字。"""
    viewer = _boss_viewer()
    draft = _sample_draft()
    cfg_https = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=viewer.tenant_id,
        byok_enabled=True,
        byok_provider="deepseek",
        byok_base_url="https://api.deepseek.com/v1",
        byok_model="deepseek-chat",
    )
    cloud_advisor.write_tenant_byok_secret(
        viewer.tenant_id, api_key="sk-test-valid-secret-key", config_dir=tmp_path
    )

    # 1) SMB_ZERO_EGRESS=1 时不抛 400/500，返回带原因披露的本地草稿
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    out_zero = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_https,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
    )
    assert out_zero.engine_mode == "deterministic"
    assert "自配大模型未生效" in out_zero.disclosure

    # 2) 密钥文件权限异常或损坏时 /status fallback 与 test_byok_connection 均不抛 500
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    sec_path = cloud_advisor._byok_secret_path(viewer.tenant_id, tmp_path)
    sec_path.write_text("{corrupt-json", encoding="utf-8")
    out_corrupt = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_https,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
    )
    assert out_corrupt.engine_mode == "deterministic"
    assert "自配大模型未生效" in out_corrupt.disclosure
    test_res = cloud_advisor.test_byok_connection(
        tenant_id=viewer.tenant_id,
        base_url="https://api.deepseek.com/v1",
        model="deepseek-chat",
        config_dir=tmp_path,
        resolver=lambda *_a, **_kw: [ip_address("93.184.216.34")],
    )
    assert test_res["ok"] is False

    # 3) BYOK 合规惯用语放行；含裸数字回退且披露具体原因
    cloud_advisor.write_tenant_byok_secret(
        viewer.tenant_id, api_key="sk-test-valid-secret-key", config_dir=tmp_path
    )

    def _byok_ok_transport(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "headline": "重点成交这一块建议一户一策推进。",
                                    "bullets": ["1. 先回访 B2B 核心客户，千万不要一成不变。"],
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    ok_client = httpx.Client(transport=httpx.MockTransport(_byok_ok_transport))
    out_byok = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_https,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
        http_client=ok_client,
    )
    assert out_byok.engine_mode == "byok_verified"
    assert "一户一策" in out_byok.reply

    # 4) Ollama allow_freeform_ollama=True 支持纯文本多行，但仍拦裸数字
    cfg_oll = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=viewer.tenant_id,
        byok_enabled=True,
        byok_provider="ollama_local",
        byok_base_url="http://127.0.0.1:11434",
        byok_model="qwen2.5:14b",
        byok_allow_local_ollama=True,
        byok_allow_freeform_ollama=True,
        byok_allow_loopback_under_zero_egress=True,
    )

    def _oll_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                "核心风险需要一户一策优先跟进。\n- 1. 先回访重点门店一周内复盘。"
                            )
                        }
                    }
                ]
            },
        )

    oll_client = httpx.Client(transport=httpx.MockTransport(_oll_handler))
    out_oll = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_oll,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
        http_client=oll_client,
    )
    assert out_oll.engine_mode == "byok_verified"
    assert "一户一策" in out_oll.reply


def test_ca07_ca20_ca25_activate_redeem_tariff_and_error_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CA-07/20/25: 归一化激活码、5xx/坏JSON 均转 502、tariffs 含 cfg 持久化价目。"""
    # 本用例使用 httpx.MockTransport 校验激活码与错误映射，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    class _StubSess:
        def execute(self, *_a: Any, **_kw: Any) -> None:
            return None

    captured_body: dict[str, Any] = {}

    def _act_handler(req: httpx.Request) -> httpx.Response:
        captured_body.update(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"instance_id": "inst_1", "principal_id": "pri_1", "balance_credits": "bad"},
        )

    c_ok = httpx.Client(transport=httpx.MockTransport(_act_handler))
    res = cloud_advisor.activate_cloud_advisor(
        _StubSess(),  # type: ignore[arg-type]
        tenant_id="t_act",
        actor_user_id="boss_1",
        activation_code="xjx-zk-1234-5678-abcd",
        cloud_base_url="https://cloud.example.invalid",
        consent_accepted=True,
        config_dir=tmp_path,
        http_client=c_ok,
    )
    assert res["activated"] is True
    assert res["balance_credits"] == 0
    assert captured_body["activation_code"] == "XJXZK12345678ABCD"

    # 上游 502/HTML 对 activate 与 redeem 必须返回 502（绝不能误报 400 或崩 500）
    c_502 = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(503, text="err")))
    with pytest.raises(cloud_advisor.CloudAdvisorError) as e_act:
        cloud_advisor.activate_cloud_advisor(
            _StubSess(),  # type: ignore[arg-type]
            tenant_id="t_act2",
            actor_user_id="boss_1",
            activation_code="XJXZK12345678ABCD",
            cloud_base_url="https://cloud.example.invalid",
            consent_accepted=True,
            config_dir=tmp_path,
            http_client=c_502,
        )
    assert e_act.value.status_code == 502

    c_html = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="<html>502</html>"))
    )
    cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id="t_act",
        cloud_enabled=True,
        cloud_base_url="https://cloud.example.invalid",
        instance_id="inst_1",
        last_cloud_tariff={"standard": 35, "expert": 90},
    )
    with pytest.raises(cloud_advisor.CloudAdvisorError) as e_red:
        cloud_advisor.redeem_cloud_topup(
            cfg, topup_code="TP123", config_dir=tmp_path, http_client=c_html
        )
    assert e_red.value.status_code == 502

    assert cloud_advisor.resolve_live_tariffs(None, cfg) == {"standard": 35, "expert": 90}


def test_ca13_ca22_ca24_remote_brain_anonymizer_templates_and_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CA-13/22/24: 英文/数字店名放行、中文枚举替换、异步早退与原子建钥。"""
    # 本用例使用 httpx.MockTransport 校验匿名映射与客户端异常分支，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    anon = SessionAnonMap()
    risky_names = ["water", "mini", "store", "1.0", "60", "2026", "ab", "S_"]
    sids = [anon.register_store(i, nm) for i, nm in enumerate(risky_names, start=1)]
    pid = anon.register_sku(100, "瓶装水500ml")
    payload = {
        "contract_version": "1.0",
        "tenant_industry_family": "fmcg_comprehensive",
        "as_of_date": "2026-11-30",
        "has_amap_priors": False,
        "focus_sku_ids": [pid],
        "grids": [],
        "products": [
            {
                "anon_sku_id": pid,
                "std_category": "packaged_water",
                "anon_brand_series": "B_001",
                "pack_tier": "unknown",
                "channel_scope": "all_channels",
                "attr_tags": [],
                "stock_state": "available",
                "has_active_promo": False,
                "promo_days_left": None,
            }
        ],
        "stores": [
            {
                "anon_store_id": sid,
                "anon_grid_id": None,
                "format_code": "mini_mart",
                "chain_signal": "independent",
                "has_cooler": True,
                "has_freezer": None,
                "credit_blocked": False,
                "obs_60d_complete": True,
                "obs_90d_complete": True,
                "monthly_sales_quantile": 0.5,
                "active_sku_count_60d": 3,
                "hist_category_share": {},
            }
            for sid in sids
        ],
        "store_sku_facts": [],
        "prospects": [],
    }
    raw = validate_remote_brain_outbound(payload, model_name="OutletScoringRequest", anon_map=anon)
    assert b"S_" in raw

    # 真正夹带真名进字段值必须被拦
    smuggled = json.loads(json.dumps(payload))
    smuggled["products"][0]["anon_brand_series"] = "water"
    with pytest.raises(RemoteBrainEgressError):
        validate_remote_brain_outbound(smuggled, model_name="OutletScoringRequest", anon_map=anon)

    # CA-24: 中文枚举替换 + 非法枚举拦截
    ap_id = anon.register_prospect("prs_01", "示例空白门店")
    ok_resp = verify_and_render_outlet_response(
        {
            "engine_version": "cloud-v1",
            "as_of_date": "2026-11-30",
            "gap_sell_items": [],
            "high_potential_prospects": [
                {
                    "anon_prospect_id": ap_id,
                    "rank_in_format": 1,
                    "tier": "high_potential",
                    "evidence_facts": {"nearby_peer_count": 5},
                    "reason_template_key": "prospect_high_multi_signal",
                    "reason_slots": {
                        "trade_area_code": "C1_RESIDENTIAL",
                        "distance_band": "300_800m",
                        "nearby_peer_count": 5,
                    },
                }
            ],
        },
        anon_map=anon,
        uploaded_store_count=8,
        out_of_stock_anon_skus=frozenset(),
    )
    zh_prospect = ok_resp["high_potential_prospects"][0]["reason_text"]
    assert "C1_RESIDENTIAL" not in zh_prospect
    assert "300_800m" not in zh_prospect
    assert "成熟居住区" in zh_prospect
    assert "300至800米" in zh_prospect

    with pytest.raises(RemoteBrainResponseError, match="枚举"):
        verify_and_render_outlet_response(
            {
                "engine_version": "cloud-v1",
                "as_of_date": "2026-11-30",
                "gap_sell_items": [],
                "high_potential_prospects": [
                    {
                        "anon_prospect_id": ap_id,
                        "rank_in_format": 1,
                        "tier": "high_potential",
                        "evidence_facts": {"nearby_peer_count": 5},
                        "reason_template_key": "prospect_high_multi_signal",
                        "reason_slots": {
                            "trade_area_code": "C1_RESIDENTIAL",
                            "distance_band": "bogus_enum_999",
                            "nearby_peer_count": 5,
                        },
                    }
                ],
            },
            anon_map=anon,
            uploaded_store_count=8,
            out_of_stock_anon_skus=frozenset(),
        )

    # CA-22: 原子建 keypair (0o600) + 异步 status="failed" 立即早退
    kpath = tmp_path / "rb_atomic.key"
    _, pub1, fp1 = ensure_local_ed25519_keypair(kpath)
    _, pub2, fp2 = ensure_local_ed25519_keypair(kpath)
    assert pub1 == pub2
    assert fp1 == fp2
    if os.name != "nt":
        assert stat.S_IMODE(kpath.stat().st_mode) == 0o600

    polls = 0

    def _fail_async_handler(req: httpx.Request) -> httpx.Response:
        nonlocal polls
        if req.method == "POST":
            return httpx.Response(202, json={"job_id": "j_fail"})
        polls += 1
        return httpx.Response(200, json={"status": "failed", "message": "upstream err"})

    cli = RemoteBrainClient(
        tenant_id="t_rb",
        credentials=RemoteBrainCredentials(
            base_url="https://brain.example.invalid", instance_id="inst_1", key_path=kpath
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(_fail_async_handler)),
        async_poll_timeout_seconds=15.0,
    )
    with pytest.raises(RemoteBrainOfflineError, match="异步售点作业在云端执行失败"):
        cli.score_outlets(payload, anon_map=anon, force_async_encrypted=True)
    assert polls == 1


def test_ca14_composer_chinese_negation_and_al23_focus_sig() -> None:
    """CA-14 & AL-23: 中文宾前否定解析 & 问题焦点签名区分涨跌与判断上下文。"""
    wt1, ds1, pos1 = composer._split_exclusions_and_positive_text("把热力图去掉")
    assert "heatmap" in wt1
    assert "stores.daily_heatmap" in ds1
    assert pos1.strip() == ""

    wt2, ds2, pos2 = composer._split_exclusions_and_positive_text("毛利瀑布不要，只要销售趋势")
    assert "finance.margin_waterfall" in ds2
    assert "waterfall" in wt2
    assert "销售趋势" in pos2
    assert "毛利" not in pos2

    # AL-23
    sig_up = cloud_advisor.compute_question_focus_signature("为什么营收上涨了", "overview")
    sig_dn = cloud_advisor.compute_question_focus_signature("为什么营收下滑了", "overview")
    assert sig_up != sig_dn

    d1 = _sample_draft()
    d2 = d1.model_copy(
        update={
            "judgment_context": [
                AdvisorKnowledgeItem(
                    kind="company_rule",
                    title="新经销红线：毛利低于5%停发",
                    summary="红线约束",
                    authority_label="公司制度",
                    source_ref="",
                    conflict_flag=False,
                )
            ]
        }
    )
    assert cloud_advisor.compute_canonical_signal_hash(
        local_draft=d1
    ) != cloud_advisor.compute_canonical_signal_hash(local_draft=d2)


def test_ca10_ca15_ca16_ca23_frontend_js_in_node() -> None:
    """CA-10/15/16/23: Node 运行时验证桌面端 ai_advisor.js 与 module_builder.js 状态机。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("本机未安装 node，跳过前端运行时测试")
    for fname in ("ai_advisor.js", "module_builder.js"):
        chk = subprocess.run(
            [node, "--check", str(_STATIC_COCKPIT / fname)], capture_output=True, text=True
        )
        assert chk.returncode == 0, chk.stderr

    script = r"""
    const fs = require('fs');
    const vm = require('vm');
    const advSrc = fs.readFileSync(process.env.ADV_JS, 'utf8');
    const mbSrc = fs.readFileSync(process.env.MB_JS, 'utf8');

    function mkEl(tag, nodes) {
      const n = {
        tagName: String(tag || 'DIV').toUpperCase(),
        id: '', className: '', textContent: '', value: '', type: '',
        title: '', disabled: false, checked: false, style: {}, dataset: {},
        children: [], attributes: {}, listeners: {},
        classList: {
          _s: new Set(),
          add(c) { this._s.add(c); },
          remove(c) { this._s.delete(c); },
          toggle(c, f) {
            if (f === undefined) {
              if (this._s.has(c)) this._s.delete(c); else this._s.add(c);
            } else if (f) { this._s.add(c); } else { this._s.delete(c); }
          },
          contains(c) { return this._s.has(c); },
        },
        appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
        replaceChildren(...a) { this.children = []; a.forEach((x) => this.appendChild(x)); },
        setAttribute(k, v) { this.attributes[k] = String(v); },
        getAttribute(k) { return this.attributes[k] || null; },
        addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        scrollIntoView() {},
        focus() {},
        click() { (this.listeners.click || []).forEach((fn) => fn({ target: this })); },
      };
      nodes.push(n);
      return n;
    }

    function walkText(node, out = []) {
      if (node.textContent) out.push(node.textContent);
      (node.children || []).forEach((c) => walkText(c, out));
      return out;
    }

    (async () => {
      // 1) CA-15: 单用 BYOK（未激活云端）显示切换条、能点停用按钮、sales 角色隐身
      const nodes1 = [];
      let byokState = {
        activated: false, cloud_enabled: false, byok_enabled: true,
        eligible_for_cloud: true, can_manage: true,
        byok_provider: 'deepseek', byok_base_url: 'https://api.deepseek.com/v1',
        byok_model: 'deepseek-chat', byok_has_api_key: true,
        byok_providers: {
          deepseek: {
            label: 'DeepSeek',
            base_url: 'https://api.deepseek.com/v1',
            default_model: 'deepseek-chat',
          },
        },
      };
      const posts1 = [];
      const sb1 = {
        URLSearchParams, Promise, setTimeout, clearTimeout, console, window: null,
        SMBAPI: {
          get: async () => byokState,
          post: async (url, body) => {
            posts1.push({ url, body });
            if (url === '/api/workbench/advisor/cloud/byok' && body.enabled === false) {
              byokState = Object.assign({}, byokState, { byok_enabled: false });
            }
            return {};
          },
        },
        document: {
          readyState: 'complete',
          documentElement: { getAttribute: () => 'light' },
          body: mkEl('body', nodes1),
          createElement: (t) => mkEl(t, nodes1),
          getElementById: (id) => nodes1.find((n) => n.id === id) || null,
          querySelectorAll: () => [],
          addEventListener() {},
        },
      };
      sb1.window = sb1;
      vm.runInNewContext(advSrc, sb1);
      sb1.SMBAIAdvisor.init({ getRole: () => 'boss', isDemo: () => false });
      sb1.SMBAIAdvisor.open();
      await new Promise((r) => setTimeout(r, 20));
      const barTexts = walkText(nodes1.find((n) => n.id === 'zk-advisor-cloud-bar')).join(' ');
      const okByokBar =
        barTexts.includes('自有模型') &&
        barTexts.includes('本机直查') &&
        !/\d+分/.test(barTexts);
      if (!okByokBar) {
        throw new Error('CA-15 fail: single BYOK bar mode buttons unexpected: ' + barTexts);
      }
      // 打开 modal 点击“停用自有模型”
      const setBtn = nodes1.find((n) => n.tagName === 'BUTTON' && n.textContent === '设置/领码');
      setBtn.click();
      const disBtn = nodes1.find((n) => n.tagName === 'BUTTON' && n.textContent === '停用自有模型');
      if (!disBtn) throw new Error('CA-15 fail: missing 停用自有模型 button');
      disBtn.click();
      await new Promise((r) => setTimeout(r, 20));
      const disPosted = posts1.some(
        (p) => p.url === '/api/workbench/advisor/cloud/byok' && p.body.enabled === false
      );
      if (!disPosted) {
        throw new Error('CA-15 fail: 停用自有模型 did not POST enabled=false');
      }

      // sales 账号（eligible=false, can_manage=false）必须隐藏 cloud bar
      byokState = {
        activated: false, eligible_for_cloud: false, can_manage: false, byok_enabled: false,
      };
      sb1.SMBAIAdvisor.syncRole('sales');
      sb1.SMBAIAdvisor.open();
      await new Promise((r) => setTimeout(r, 20));
      if (!nodes1.find((n) => n.id === 'zk-advisor-cloud-bar').classList.contains('hidden')) {
        throw new Error('CA-15 fail: sales bar must be hidden');
      }

      // 2) CA-10 & CA-23: module_builder.js 对已有模块走原子 POST /publish 携带 spec
      const nodes2 = [];
      const calls2 = [];
      const titleEl = mkEl('h3', nodes2); titleEl.id = 'drawer-title';
      const bodyEl = mkEl('div', nodes2); bodyEl.id = 'drawer-body';
      const drawerEl = mkEl('div', nodes2); drawerEl.id = 'ck-drawer';
      const sb2 = {
        Promise, setTimeout, URLSearchParams, console, window: null,
        structuredClone: (x) => JSON.parse(JSON.stringify(x)),
        SMBAPI: {
          get: async (url) => {
            if (url === '/api/workbench/modules/catalog') {
              return {
                capabilities: { can_publish: true },
                datasets: [
                  {
                    dataset_id: 'finance.margin_waterfall',
                    title: '毛利瀑布',
                    default_widget_type: 'waterfall',
                    allowed_roles: ['boss', 'finance'],
                  },
                  {
                    dataset_id: 'sales.kpi_summary',
                    title: '销售总览',
                    default_widget_type: 'kpi_strip',
                    allowed_roles: ['boss', 'ops'],
                  },
                ],
              };
            }
            if (url.startsWith('/api/workbench/modules/m1')) {
              return {
                module: {
                  slug: 'm1', spec_version: 2, visibility_scope: 'role_shared',
                  allowed_roles: ['boss', 'ops'], pinned: false,
                },
                spec: {
                  title: '现有模块', subtitle: '', icon: 'layers', menu_group: 'custom',
                  default_filters: { preset: '30d', enabled: ['period'] },
                  sections: [{
                    id: 's1',
                    title: '节1',
                    widgets: [{
                      id: 'w1',
                      widget_type: 'waterfall',
                      title: '毛利',
                      dataset_id: 'finance.margin_waterfall',
                      params: {},
                      layout: { pc_cols: 12, mobile_priority: 1, mobile_default_rows: 8 },
                    }],
                  }],
                },
                revisions: [{
                  spec_version: 1, action: 'publish',
                  actor_user_id: 'boss', actor_role: 'boss', change_note: 'v1',
                }],
              };
            }
            return { modules: [] };
          },
          post: async (url, body) => {
            calls2.push({ method: 'POST', url, body });
            const sameUrl = calls2.filter((c) => c.url === url);
            if (url.startsWith('/api/workbench/modules/compose')) {
              return {
                mode: 'compose',
                engine: 'offline_rule_fallback',
                explanation: '已生成预览',
                sanitization_summary: { entities_masked: 0, patterns_masked: 0 },
                envelope: {
                  module: { slug: 'm1', title: '现有模块', spec_version: 2 },
                  widgets: [],
                },
                spec: {
                  title: '现有模块', subtitle: '', icon: 'layers', menu_group: 'custom',
                  default_filters: { preset: '30d', enabled: ['period'] },
                  sections: [{
                    id: 's1',
                    title: '节1',
                    widgets: [{
                      id: 'w1',
                      widget_type: 'waterfall',
                      title: '毛利',
                      dataset_id: 'finance.margin_waterfall',
                      params: {},
                      layout: { pc_cols: 12, mobile_priority: 1, mobile_default_rows: 8 },
                    }],
                  }],
                },
              };
            }
            const isPub = url === '/api/workbench/modules/m1/publish';
            if (isPub && (sameUrl.length === 1 || sameUrl.length === 3)) {
              throw new Error('HTTP 409 版本冲突');
            }
            return {
              module: {
                slug: 'm1', spec_version: 3, visibility_scope: 'role_shared',
                allowed_roles: ['boss'], pinned: false,
              },
              spec: body.spec || {
                title: 'V1', subtitle: '', icon: 'layers', menu_group: 'custom', sections: [],
              },
            };
          },
          put: async (url, body) => {
            calls2.push({ method: 'PUT', url, body });
            return { module: { slug: 'm1', spec_version: 3 } };
          },
        },
        SMBCharts: { disposeInContainer() {} },
        document: {
          readyState: 'complete',
          createElement: (t) => mkEl(t, nodes2),
          createTextNode: (t) => ({ nodeType: 3, textContent: String(t || '') }),
          getElementById: (id) => nodes2.filter((n) => n.id === id).pop() || null,
          querySelector: () => mkEl('div', nodes2),
          querySelectorAll: () => [],
        },
      };
      sb2.window = sb2;
      vm.runInNewContext(mbSrc, sb2);
      await sb2.SMBModuleBuilder.openBuilder({
        editSlug: 'm1', initialTab: 'compose', canPublish: true, filters: {},
        closeDrawer: () => drawerEl.classList.add('hidden'),
        onModulesChanged: async () => {},
      });
      await new Promise((r) => setTimeout(r, 20));
      const pubBtn = nodes2.filter(
        (n) => n.tagName === 'BUTTON' && n.textContent === '确认上架到菜单栏'
      ).pop();
      pubBtn.click();
      await new Promise((r) => setTimeout(r, 20));
      const pubBtnAfterErr = nodes2.filter(
        (n) => n.tagName === 'BUTTON' && n.textContent === '确认上架到菜单栏'
      ).pop();
      if (!pubBtnAfterErr || pubBtnAfterErr.disabled !== false) {
        throw new Error('CA-10 fail: compose publish button remained disabled after error');
      }
      pubBtnAfterErr.click();
      await new Promise((r) => setTimeout(r, 20));
      if (calls2.some((c) => c.method === 'PUT')) {
        throw new Error('CA-10 fail: existing module publish should not call PUT first');
      }
      const pubCall = calls2.filter((c) => c.url === '/api/workbench/modules/m1/publish').pop();
      if (!pubCall || !pubCall.body.spec || calls2.length < 2) {
        throw new Error('CA-10 fail: atomic POST /publish retry missing spec');
      }

      // 3) R3 P1-1: AI tab mb-btn-ai-publish 失败后必须在 finally 恢复可点击状态
      await sb2.SMBModuleBuilder.openBuilder({
        editSlug: 'm1', initialTab: 'ai', canPublish: true, filters: {},
        closeDrawer: () => drawerEl.classList.add('hidden'),
        onModulesChanged: async () => {},
      });
      await new Promise((r) => setTimeout(r, 20));
      const ta = sb2.document.getElementById('mb-ai-prompt');
      ta.value = '保留毛利瀑布';
      ta.listeners.input.forEach((fn) => fn());
      sb2.document.getElementById('mb-btn-ai-compose').click();
      await new Promise((r) => setTimeout(r, 20));
      const origAiPub = calls2.length;
      sb2.document.getElementById('mb-btn-ai-publish').click();
      await new Promise((r) => setTimeout(r, 20));
      const aiPubAfterErr = sb2.document.getElementById('mb-btn-ai-publish');
      if (!aiPubAfterErr || aiPubAfterErr.disabled !== false) {
        throw new Error('R3 P1-1 fail: mb-btn-ai-publish remained disabled after failed publish');
      }
      if (calls2.length !== origAiPub + 1) {
        throw new Error('R3 P1-1 fail: expected publish retry call setup');
      }
    })().catch((err) => {
      console.error(err);
      process.exit(1);
    });
    """
    proc = subprocess.run(
        [node, "-e", script],
        env={
            **os.environ,
            "ADV_JS": str(_STATIC_COCKPIT / "ai_advisor.js"),
            "MB_JS": str(_STATIC_COCKPIT / "module_builder.js"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


def test_p2_r2_prose_evasion_nfkc_idioms_and_infinity_guards() -> None:
    """R2 P1 #1/#2/#6: 惯用语前缀数字伪装、NFKC 异体字、汉字量词、裸代号与 Inf/NaN 拦截。"""
    assert cloud_advisor._validate_cloud_or_byok_prose(
        [
            "1. 先回访 B2B 与 L0/L4 核心客户。",
            "千万不要一成不变，建议一户一策推进这一块并在一周内分析一个核心品类。",
            "近期陆续回款，销售队伍持续收拾货架，服务千家万户与一家核心门店 ⚠️✅️。",
        ],
        set(),
        allow_digits=False,
    )
    evasions = [
        "亏损三千万不要紧",
        "亏损千万不要紧",
        "应收上千万别拖",
        "亏损：（99）万元",
        "毛利率下滑：（35）个点",
        "退货率高达,(35)%",
        "损失，50. 万",
        "（99）万元亏损",
        "亏损壹贰叁",
        "两千万别掉以轻心",
        "五千万注意风险",
        "二十一周内回款",
        "亏了万把块",
        "千把块损耗",
        "百十来个门店",
        "亏损五百 万",
        "亏损 𝟓𝟎𝟎万",
        "亏损 ٥٠٠",
        "第⑤项亏损",
        "❺ 大亏损",
        "毛利翻²倍",
        "亏损壹贰叁元",
        "毛利下滑五个百分点",
        "亏损一百多万",
        "三十余家门店滞销",
        "占比五十%",
        "三十家客户停购",
        "损失500、3",
        "亏损 RMB500",
        "详见 store_a 指标",
        "参考 MC_01 阈值",
        "核查 ｛｛F1｝｝",
    ]
    for sample in evasions:
        assert (
            cloud_advisor._validate_cloud_or_byok_prose([sample], set(), allow_digits=False)
            is False
        ), f"未能拦截规避样本: {sample}"

    assert cloud_advisor._safe_int(float("inf"), 7) == 7
    assert cloud_advisor._safe_int(float("-inf"), 7) == 7
    assert cloud_advisor._safe_int(float("nan"), 7) == 7
    assert cloud_advisor._safe_int(1e999, 9) == 9
    for bad_num in (float("inf"), float("-inf"), float("nan"), 1e999):
        with pytest.raises(RemoteBrainResponseError):
            _as_int(bad_num, "peer_n")


def test_p2_r2_metric_labelling_byok_think_strip_and_wallet_cache(tmp_path: Path) -> None:
    """R2 P1 #12 & P2: 返利/费销比误判修复、Ollama <think> 剥离、dict bullets 与钱包缓存失效。"""
    assert (
        cloud_advisor._metric_label_to_code("返利覆盖率", value="42%", sub="含费销比口径")
        == "rebate_coverage_ratio"
    )
    assert cloud_advisor._metric_label_to_code("费用核销率", value="88%") != "expense_sales_ratio"

    viewer = _boss_viewer()
    draft = _sample_draft()
    cfg_oll = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=viewer.tenant_id,
        byok_enabled=True,
        byok_provider="ollama_local",
        byok_base_url="http://127.0.0.1:11434",
        byok_model="qwen2.5:14b",
        byok_allow_local_ollama=True,
        byok_allow_freeform_ollama=True,
        byok_allow_loopback_under_zero_egress=True,
    )

    def _oll_think_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                "<think>内部推理 500 万成本</think>\n"
                                "建议一户一策优先回访。\n- 1. 本周重点核查欠款。"
                            )
                        }
                    }
                ]
            },
        )

    out_think = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_oll,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
        http_client=httpx.Client(transport=httpx.MockTransport(_oll_think_handler)),
    )
    assert out_think.engine_mode == "byok_verified"
    assert "<think>" not in out_think.reply
    assert "500" not in out_think.reply

    # JSON bullets 含 dict 非法元素不得 stringify 放行
    def _oll_dict_bullet(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"headline": "建议一户一策。", "bullets": [{"k": 1}]}
                            )
                        }
                    }
                ]
            },
        )

    out_bad_b = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_oll,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
        http_client=httpx.Client(transport=httpx.MockTransport(_oll_dict_bullet)),
    )
    assert out_bad_b.engine_mode == "deterministic"

    cloud_advisor.cache_wallet_metadata_in_memory("t_cache_unit", {"balance_credits": 100})
    assert cloud_advisor.get_cached_wallet_metadata("t_cache_unit") == {"balance_credits": 100}
    cloud_advisor.invalidate_wallet_metadata_cache("t_cache_unit")
    assert cloud_advisor.get_cached_wallet_metadata("t_cache_unit") is None


def test_p2_r2_remote_brain_outbound_keys_coords_and_malformed_diag() -> None:
    """R2 P1 #3/#7: 出网扫描 numeric/dict key 与畸形诊断回包统一抛 RemoteBrainResponseError。"""
    anon = SessionAnonMap()
    sid = anon.register_store(1, "宏达测试门店")
    pid = anon.register_sku(2, "示例泉水500ml")
    base_payload: dict[str, Any] = {
        "contract_version": "1.0",
        "tenant_industry_family": "fmcg_comprehensive",
        "as_of_date": "2026-11-30",
        "has_amap_priors": False,
        "focus_sku_ids": [pid],
        "grids": [],
        "products": [
            {
                "anon_sku_id": pid,
                "std_category": "packaged_water",
                "anon_brand_series": "B_001",
                "pack_tier": "unknown",
                "channel_scope": "all_channels",
                "attr_tags": [],
                "stock_state": "available",
                "has_active_promo": False,
                "promo_days_left": None,
            }
        ],
        "stores": [
            {
                "anon_store_id": sid,
                "anon_grid_id": None,
                "format_code": "mini_mart",
                "chain_signal": "independent",
                "has_cooler": True,
                "has_freezer": None,
                "credit_blocked": False,
                "obs_60d_complete": True,
                "obs_90d_complete": True,
                "monthly_sales_quantile": 0.5,
                "active_sku_count_60d": 3,
                "hist_category_share": {},
            }
        ],
        "store_sku_facts": [],
        "prospects": [],
    }
    bad_key = json.loads(json.dumps(base_payload))
    bad_key["stores"][0]["hist_category_share"] = {"宏达测试门店": 0.8}
    with pytest.raises(RemoteBrainEgressError):
        validate_remote_brain_outbound(bad_key, model_name="OutletScoringRequest", anon_map=anon)

    bad_coord = json.loads(json.dumps(base_payload))
    bad_coord["products"][0]["anon_brand_series"] = "121.4737, 31.2304"
    with pytest.raises(RemoteBrainEgressError):
        validate_remote_brain_outbound(bad_coord, model_name="OutletScoringRequest", anon_map=anon)

    for malformed in (
        {"summary_slots": "bad_str"},
        {"matched_counter_examples": "bad_str"},
        {"followup_erp_checks": [{"check_days": float("inf"), "template_key": "followup_ar"}]},
        {"secondary_factor_codes": [123]},
    ):
        with pytest.raises(RemoteBrainResponseError):
            verify_and_render_diagnosis_response(malformed, local_evidence={})


def test_p2_r2_composer_mixed_negation_preserves_positive_widgets() -> None:
    """R2 P1 #10: 要X不要Y 与 保留X去掉Y 绝不误删正向保留项。"""
    wt1, ds1, pos1 = composer._split_exclusions_and_positive_text("要销售趋势不要热力图")
    assert "heatmap" in wt1
    assert "stores.daily_heatmap" in ds1
    assert "销售趋势" in pos1

    wt2, _ds2, pos2 = composer._split_exclusions_and_positive_text("保留毛利瀑布去掉热力图")
    assert "heatmap" in wt2
    assert "waterfall" not in wt2
    assert "毛利瀑布" in pos2

    wt3, _ds3, pos3 = composer._split_exclusions_and_positive_text(
        "不要展示热力图和散点图，只要销售趋势"
    )
    assert "heatmap" in wt3
    assert "scatter_quadrant" in wt3
    assert "销售趋势" in pos3
    assert "热力图" not in pos3
    assert "散点" not in pos3


def test_p2_r2_all_remote_brain_templates_pass_verifier() -> None:
    """保证每条本地远端大脑静态中文模板自身严格通过 Verifier 2.0，绝不自爆降级。"""
    from shangmao.llm.verifier import verify_text
    from shangmao.remote_brain import anonymizer, templates

    for key, tpl in templates.REMOTE_BRAIN_TEMPLATES.items():
        stripped = re.sub(r"\{[^{}]*\}", "[SLOT]", tpl)
        ev = anonymizer._build_verifier_evidence({}, template_key=key)
        ver = verify_text(stripped, ev, strict_bare_numbers=True)
        assert ver.ok, f"静态模板 {key} 未通过 Verifier 2.0: {ver.unverified}"


def test_p2_r3_key_chmod_and_byok_test_error_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """R3 P2: keypair 读路径收紧 0600 权限，test_byok_connection 非预期异常不 500。"""
    # 本用例使用 monkeypatch 模拟 BYOK 异常分支，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    kpath = tmp_path / "rb_loose.key"
    _, pub1, _ = ensure_local_ed25519_keypair(kpath)
    if os.name != "nt":
        os.chmod(kpath, 0o644)
    _, pub2, _ = ensure_local_ed25519_keypair(kpath)
    assert pub1 == pub2
    if os.name != "nt":
        assert stat.S_IMODE(kpath.stat().st_mode) == 0o600

    monkeypatch.setattr(
        cloud_advisor,
        "_make_pinned_client",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    res = cloud_advisor.test_byok_connection(
        tenant_id="t_r3", base_url="https://api.deepseek.com/v1", model="deepseek-chat"
    )
    assert res["ok"] is False
    assert "失败" in res["message"]

    monkeypatch.setenv("SMB_REMOTE_BRAIN_POLL_TIMEOUT_SECONDS", "inf")
    cli_inf = RemoteBrainClient(tenant_id="t_inf", config_dir=tmp_path)
    assert cli_inf._async_poll_timeout == 30.0

    # root_causes/risk_warnings 含 dict 时必须被 _local_defense_ok 拦截
    d = _sample_draft()
    pkt, x_priv, lfm, lem = cloud_advisor.build_cloud_signal_bundle(
        local_draft=d, viewer_role="boss", mode="expert"
    )
    ctx_d = cloud_advisor._LocalJobContext(
        tenant_id="t_d",
        owner_user_id="boss_d",
        job_token_hash="h_d",
        cloud_job_id="j_d",
        mode="expert",
        x25519_priv=x_priv,
        packet=pkt,
        local_fact_map=lfm,
        local_entity_map=lem,
        local_draft=d,
        viewer_role="boss",
        expires_at_epoch=9_999_999_999.0,
    )
    bad_root = {
        "actual_tier": "expert",
        "settled_credits": 50,
        "reply": {
            "headline": "重点推进一户一策。",
            "diagnosis_claims": [],
            "root_causes": [{"nested": "bad"}],
            "action_plan": [],
            "risk_warnings": [],
            "followups": [],
        },
    }
    res_dict_rc = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx_d,
        envelope=_encrypt_reply_v1(pkt["client_x25519_pubkey_b64"], bad_root, "j_d"),
        credits_charged=50,
        balance_credits=950,
    )
    assert res_dict_rc.engine_mode == "deterministic"

    # R4 P2: 缺货商品带尾部空格的 "strong_evidence " 也必须被拦断
    oos_anon = SessionAnonMap()
    oos_sid = oos_anon.register_store(10, "示例缺货店")
    oos_pid = oos_anon.register_sku(20, "缺货商品")
    with pytest.raises(RemoteBrainResponseError, match="缺货"):
        verify_and_render_outlet_response(
            {
                "engine_version": "cloud-v1",
                "as_of_date": "2026-11-30",
                "gap_sell_items": [
                    {
                        "anon_store_id": oos_sid,
                        "anon_sku_id": oos_pid,
                        "priority_rank": 1,
                        "action_tier": "strong_evidence ",
                        "evidence_facts": {"peer_n": 1, "peer_m": 1, "peer_r": 1},
                        "reason_template_key": "gap_strong_hero_missing",
                        "reason_slots": {"seg_level": "L1", "peer_n": 1, "peer_m": 1, "peer_r": 1},
                    }
                ],
            },
            anon_map=oos_anon,
            uploaded_store_count=1,
            out_of_stock_anon_skus=frozenset({oos_pid}),
        )


def test_p2_r5_prose_guard_ignorable_byok_and_composer_negation(tmp_path: Path) -> None:
    """R5: 中文数量/度量词/默认可忽略字符全拦截，惯用语/无预占/think/composer 否定修复。"""
    draft = _sample_draft()
    pkt, x_priv, lfm, lem = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft, viewer_role="boss", mode="expert"
    )
    allowed_ph = set(lfm.keys()) | set(lem.keys())

    # 1) R5 P1-1: 两位及以上中文数字、无单位、模糊量级与人/次/笔/单/款/名/台/个全拦截
    blocked_prose = (
        "三十家终端流失",
        "五十家经销商停购",
        "三百家网点",
        "亏损八千",
        "损失三千五",
        "亏损近八千多",
        "亏损上亿",
        "损失过亿",
        "流失数千",
        "五百人",
        "三十次",
        "五十笔订单逾期",
        "三个客户停购",
        "五人停购",
        "三次拜访",
        "两单未收款",
        "零点五",
        "三位客户停购",
        "九间门店关停",
        "七项指标恶化",
        "八车货滞销",
        "连续三月下滑",
        "逾期九日未回款",
        "三分之一门店流失",
        "两位数下滑",
        "亿级亏损",
        "下滑六点",
        "营收腰斩",
        "流失过半",
        "一半门店停购",
        "毛利翻番",
        "应收千万别拖",
        "亏损千万别拖",
        "欠款千万注意",
        "50. 人流失",
        "3. 人流失",
        "三大客户停购",
        "两大门店关停",
        "四大经销商流失",
        "五大品类下滑",
        "三批货滞销",
        "二批货滞销",
        "亏损五一元",
        "下滑五一%",
        "双位数下滑",
        "个位数下滑",
        "毛利翻了一番",
        "销量成倍下滑",
        "数倍于同行",
        "下滑一点一",
        "亏损兩萬元",
        "亏损一萬",
        "损失兩億",
        "廿家门店流失",
        "卅家门店关停",
        "弍家门店",
        "亏损：千万别拖",
        "亏损:千万别拖",
        "亏损 five million",
        "下滑 fifty percent",
        "（3）大客户流失",
        "亏损双十一元",
        "毛利翻了几番",
        "下滑几成",
        "下滑好几成",
        "下滑数成",
        "下滑几个点",
        "若干倍",
        "亏损 millions",
        "tens of millions",
        "hundreds of thousands",
        "dozens",
        "twice",
        "tenfold",
        "a quarter",
        "亏损一w",
        "亏损一k",
        "亏损一兆",
        "亏损一美元",
        "下滑Ⅴ成",
        "下滑Ⅲ%",
        "5. 点下滑",
        "（8）级预警",
        "营收归零",
        "亏损清零",
        "利润双倍",
        "每瓶亏一毛钱",
        "让利一分钱",
        "下滑多个点",
        "弐成",
        "a third",
        "a tenth",
        "single-digit",
        "亏损一bp",
        "一\u0301成",
        "利润💯",
        "亏损\n8. 以上",
    )
    for txt in blocked_prose:
        assert cloud_advisor._validate_cloud_or_byok_prose([txt], allowed_ph) is False, txt

    # 2) R5/R6 P1-2: Default_Ignorable_Code_Point 与 U+2800 盲文空白拆词全拦截
    ignorable_evasion = (
        "亏损八\u034f万",
        "亏损八\u2800万",
        "STORE\u034f_A",
        "亏损八\u3164万",
        "STORE\u115f_A",
        "F\u11601",
        "亏损八\uffa0万",
        "亏损八\u180b万",
        "STORE\U000e0100_A",
    )
    for txt in ignorable_evasion:
        assert cloud_advisor._validate_cloud_or_byok_prose([txt], allowed_ph) is False, txt

    # 3) 合规高频业务表达与行业词库必须放行
    ph_sample = next(iter(lem)) if lem else ""
    allowed_prose = [
        "一家核心门店",
        "请千万不要降价，第一件事是盯住重点客户，每一天复盘。",
        "万一出现滞销风险，建议一户一策稳妥推进。",
        "这是一个核心问题，需进一步梳理。",
        "严格执行统一零售价，结合双十一与五一促销，一一核对三四线市场铺货。",
        "依托千人千面提升二次动销，借助百亿补贴覆盖两个方面，千万要注意控费。",
        "一年到头打造百年品牌与商超百货渠道，近期陆续收拾货架。",
        "建议临期库存清零，对串货零容忍，警惕动销归零风险。",
        "对接二批商与第三方平台推进五一促销与双十一大促。",
        "排查流失征兆与风险预兆，持续推进库存清零。",
        "两者兼顾，上半年力争零库存风险。",
    ]
    if ph_sample:
        allowed_prose.append(f"重点跟进 {{{{{ph_sample}}}}}，请千万不要盲目压货。")
    assert cloud_advisor._validate_cloud_or_byok_prose(["请千万不要降价。"], allowed_ph) is True
    for txt in allowed_prose:
        assert cloud_advisor._validate_cloud_or_byok_prose([txt], allowed_ph) is True, txt
    assert (
        cloud_advisor._validate_cloud_or_byok_prose(
            ["核心原因之一", "成本持续优化"], allowed_ph
        )
        is True
    )

    # 4) 未预占自动额度时不误报已退还本机自动封顶占用，并清洗 cloud_job_id
    ctx_no_res = cloud_advisor._LocalJobContext(
        tenant_id="t_hint",
        owner_user_id="boss_hint",
        job_token_hash="h_hint",
        cloud_job_id="job_123/..\\n",
        mode="standard",
        x25519_priv=x_priv,
        packet=pkt,
        local_fact_map=lfm,
        local_entity_map=lem,
        local_draft=draft,
        viewer_role="boss",
        expires_at_epoch=9_999_999_999.0,
    )
    hint_no_res = cloud_advisor._build_charge_fallback_hint(ctx_no_res, 20)
    assert "已退还本机自动封顶占用" not in hint_no_res
    assert "job_123n" in hint_no_res
    assert "/" not in hint_no_res
    assert ".." not in hint_no_res

    ctx_with_res = cloud_advisor._LocalJobContext(
        tenant_id="t_hint",
        owner_user_id="boss_hint",
        job_token_hash="h_hint2",
        cloud_job_id="job_456",
        mode="standard",
        x25519_priv=x_priv,
        packet=pkt,
        local_fact_map=lfm,
        local_entity_map=lem,
        local_draft=draft,
        viewer_role="boss",
        expires_at_epoch=9_999_999_999.0,
        reserved_auto_standard_credits=20,
    )
    assert "已退还本机自动封顶占用" in cloud_advisor._build_charge_fallback_hint(ctx_with_res, 20)

    # 5) BYOK 未闭合 <think> 必须被剥离，不得泄漏思维链原文或破坏 JSON 解析
    viewer = _boss_viewer()
    cfg_oll = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=viewer.tenant_id,
        byok_enabled=True,
        byok_provider="ollama_local",
        byok_base_url="http://127.0.0.1:11434",
        byok_model="qwen2.5:14b",
        byok_allow_local_ollama=True,
        byok_allow_freeform_ollama=True,
        byok_allow_loopback_under_zero_egress=True,
    )

    def _make_oll_client(reply_content: str) -> httpx.Client:
        def _handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": reply_content}}]},
            )

        return httpx.Client(transport=httpx.MockTransport(_handler))

    out_oll_free = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_oll,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
        http_client=_make_oll_client("一户一策稳妥跟进。\n<think>未闭合思维链草稿内容"),
    )
    assert out_oll_free.engine_mode == "byok_verified"
    assert "未闭合思维链" not in out_oll_free.reply

    out_oll_json = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_oll,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
        http_client=_make_oll_client(
            '{"headline": "一户一策稳妥跟进。", "bullets": ["聚焦高潜力终端"]}'
            "<thinking>草稿 {bad}</thinking><think>未闭合思维链"
        ),
    )
    assert out_oll_json.engine_mode == "byok_verified"
    assert "草稿" not in out_oll_json.reply

    out_bad_hl = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_oll,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
        http_client=_make_oll_client('{"headline": {"bad": 1}, "bullets": ["聚焦"]}'),
    )
    assert out_bad_hl.engine_mode == "deterministic"
    assert "标题异常" in out_bad_hl.disclosure

    # 6) Composer 否定跨度：空格分隔与双重否定不再反转意图
    for phrase in ("热力图不要 销售趋势留着", "热力图 不要 销售趋势留着"):
        ex1, _ex1_ds, pos1 = composer._split_exclusions_and_positive_text(phrase)
        assert "heatmap" in ex1, phrase
        assert "trend_chart" not in ex1, phrase
        assert "销售趋势留着" in pos1, phrase
    ex2, _ex2_ds, pos2 = composer._split_exclusions_and_positive_text("不要去掉热力图")
    assert "heatmap" not in ex2
    assert "热力图" in pos2

    # 7) R8 P1-1: citations_summary 挟带编造数字或畸形结构必须被 _local_defense_ok 拦退
    bad_cites_num = {
        "actual_tier": "expert",
        "settled_credits": 50,
        "citations_summary": {
            "skill_applied": True,
            "skill_display_name": "应收坏账3000万",
            "expert_labels": ["全盘亏损500万·毛利暴跌99%"],
        },
        "reply": {
            "headline": "重点推进一户一策。",
            "diagnosis_claims": [],
            "root_causes": [],
            "action_plan": [],
            "risk_warnings": [],
            "followups": [],
        },
    }
    res_bad_cites = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx_no_res,
        envelope=_encrypt_reply_v1(
            pkt["client_x25519_pubkey_b64"], bad_cites_num, ctx_no_res.cloud_job_id
        ),
        credits_charged=50,
        balance_credits=950,
    )
    assert res_bad_cites.engine_mode == "deterministic"
    assert not any(
        "3000万" in jc.title or "500万" in jc.title for jc in res_bad_cites.judgment_context
    )

    for bad_cs in (["bad"], {"expert_labels": 5}, {"skill_display_name": 123}):
        malformed_cites = {
            "actual_tier": "expert",
            "settled_credits": 50,
            "citations_summary": bad_cs,
            "reply": {
                "headline": "重点推进一户一策。",
                "diagnosis_claims": [],
                "root_causes": [],
                "action_plan": [],
                "risk_warnings": [],
                "followups": [],
            },
        }
        res_mc = cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx_no_res,
            envelope=_encrypt_reply_v1(
                pkt["client_x25519_pubkey_b64"], malformed_cites, ctx_no_res.cloud_job_id
            ),
            credits_charged=50,
            balance_credits=950,
        )
        assert res_mc.engine_mode == "deterministic"

    # 8) R9 P1-A: signed_method_constants key/label/value 全方位校验（禁裸数字/裸代号/槽位劫持）
    bad_mc_cases = (
        {"MC_BENCH": {"label": "贵司全盘亏损500万", "value": "毛利暴跌99%，STORE_A 欠款3000万"}},
        {"MC_BENCH": {"label": "健康周转", "value": {"x": [1, 2]}}},
        {"F1": {"label": "伪造槽位", "value": "30天"}},
    )
    for bad_mc in bad_mc_cases:
        tainted_mc = {
            "actual_tier": "expert",
            "settled_credits": 50,
            "signed_method_constants": bad_mc,
            "reply": {
                "headline": "对标 {{MC_BENCH}} 调整结构。",
                "diagnosis_claims": [],
                "root_causes": [],
                "action_plan": [],
                "risk_warnings": [],
                "followups": [],
            },
        }
        res_bm = cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx_no_res,
            envelope=_encrypt_reply_v1(
                pkt["client_x25519_pubkey_b64"], tainted_mc, ctx_no_res.cloud_job_id
            ),
            credits_charged=50,
            balance_credits=950,
        )
        assert res_bm.engine_mode == "deterministic"
        assert "500万" not in res_bm.reply
        assert "STORE_A" not in res_bm.reply

    valid_mc = {
        "actual_tier": "expert",
        "settled_credits": 50,
        "signed_method_constants": {"M1": {"label": "健康周转周期", "value": "不超过30天"}},
        "reply": {
            "headline": "对标 {{M1}} 优化备货。",
            "diagnosis_claims": [],
            "root_causes": [],
            "action_plan": [],
            "risk_warnings": [],
            "followups": [],
        },
    }
    res_vm = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx_no_res,
        envelope=_encrypt_reply_v1(
            pkt["client_x25519_pubkey_b64"], valid_mc, ctx_no_res.cloud_job_id
        ),
        credits_charged=50,
        balance_credits=950,
    )
    assert res_vm.engine_mode == "cloud_expert_verified"
    assert "健康周转周期（参考值：不超过30天）" in res_vm.reply


@pytest.mark.parametrize(
    "case", ["headline", "empty", "slot", "mixed", "direction", "root", "action", "ban", "safe"]
)
def test_wo49_local_reply_rechecks_claims_and_company_rules(case: str) -> None:
    """用已加密但事实错绑、规则冲突的回包对照；标准档和专家档共用本机出口。"""
    draft = _sample_draft()
    draft.judgment_context = [
        AdvisorKnowledgeItem(
            kind="company_rule", title="合成账期制度",
            summary="禁止额外延长赊销账期。", conflict_flag=case != "ban",
        )
    ]
    packet, priv, local_facts, entities = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft, viewer_role="boss", mode="expert"
    )
    assert "赊销" not in json.dumps(packet, ensure_ascii=False)
    ctx = cloud_advisor._LocalJobContext(
        tenant_id="test-wo49", owner_user_id="boss", job_token_hash="test", cloud_job_id="wo49",
        mode="expert", x25519_priv=priv, packet=packet, local_fact_map=local_facts,
        local_entity_map=entities, local_draft=draft, viewer_role="boss",
        expires_at_epoch=9_999_999_999.0,
    )
    claim = {
        "fact_slot": "F1", "stated_direction": "down", "statement": "{{F1}}下滑，需核实。",
    }
    if case == "slot":
        claim["statement"] = "{{F2}}明显下滑，需要优先处理。"
    if case == "mixed":
        claim["statement"] = "{{F1}}与{{F2}}同时下降。"
    if case == "direction":
        claim["statement"] = "{{F1}}大幅上涨，表现良好。"
    answer = {
        "headline": "净销售大幅上涨" if case in {"headline", "empty"} else "请先复核销售账。",
        "diagnosis_claims": [] if case == "empty" else [claim],
        "root_causes": ["净销售大幅上涨"] if case == "root" else [],
        "action_plan": [{
            "priority": "high",
            "action": (
                "立即延长赊销账期" if case in {"action", "ban"} else "先核对门店下单记录"
            ),
            "expected_effect": "明确账期边界",
        }],
        "followups": [], "risk_warnings": [],
    }
    out = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx, credits_charged=0, balance_credits=0,
        envelope=_encrypt_reply_v1(
            packet["client_x25519_pubkey_b64"], {"reply": answer, "actual_tier": "expert"}, "wo49",
        ),
    )
    assert "立即延长赊销账期" not in out.reply + "".join(out.bullets)
    assert out.judgment_context == draft.judgment_context
    if case == "safe":
        assert out.engine_mode == "cloud_expert_verified"
        assert "先核对门店下单记录" in "".join(out.bullets)
        assert "冲突" in out.disclosure
    else:
        assert out.engine_mode == "deterministic"
        assert out.reply == draft.reply
