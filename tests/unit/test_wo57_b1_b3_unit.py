"""WO-57 批次 B3 专项单元与对抗回归测试。

覆盖：
- B3.1：BYOK 系统提示仅列当前请求真实存在的合法占位符（移除硬编码 {{STORE_A}} 自杀），
  合法回复经 `<think attr=...>` 剥离后通过 `byok_verified`，未授权 `{{STORE_A}}` 仍被拦截；
  敏感意图未开 waiver 明确披露原因；
- B3.2（Z-P1-12）：云端 v2 AAD 解密后强制校验明文 actual_tier / settled_credits 与认证信封一致；
- B3.3：云端空回包 `reply={}` / 纯空白正文严禁标为 `cloud_expert_verified`，强制回退 deterministic；
- B3.4：B 组本机润色 Q01（75 单不跨逗号错绑退货 + 近30天时长）、Q04/Q10（1位 vs 2位百分比精度）、
  右开 `period_end` 剥离为 `period_label`，同时保住 `成本，5000 元` 等既有安全红线。
"""

from __future__ import annotations

import base64
import json
from decimal import Decimal
from ipaddress import ip_address
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric, AdvisorSignal
from shangmao.llm.verifier import verify_text

pytestmark = pytest.mark.unit


def _make_boss_viewer(tenant_id: str = "t_wo57_unit") -> ViewerContext:
    return ViewerContext(
        tenant_id=tenant_id,
        user_id="boss_wo57",
        role="boss",
        is_demo=False,
        auth_method="session",
    )


def _sample_signal_draft(intent: str = "overview") -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent=intent,
        intent_label="经营全貌速览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply="2026-12-01 ~ 2026-12-15：净销售 ¥248,987.70，环比下滑 6.2%，近30天铺货率 82.1%。",
        metrics=[
            AdvisorMetric(
                label="比上期涨跌",
                value="-¥16,450.00",
                sub="环比 -6.2%",
                signal=AdvisorSignal(
                    code="revenue_mom",
                    denominator="baseline_net_sales",
                    delta=Decimal("-6.2"),
                ),
                tone="bad",
            ),
            AdvisorMetric(
                label="终端铺货率",
                value="82.1%",
                sub="终端 23/28 家",
                signal=AdvisorSignal(
                    code="sku_distribution_rate",
                    denominator="stores",
                ),
                tone="good",
            ),
        ],
        bullets=["建议核查主力终端复购。"],
        disclosure="经营总览（期间 2026-12-01 ~ 2026-12-15；单事实域净销售口径）",
    )


def _encrypt_reply_v2(
    client_pub_b64: str,
    clear_payload: dict[str, Any],
    *,
    job_id: str,
    principal_id: str,
    env_tier: str,
    env_credits: int,
) -> dict[str, Any]:
    client_pub = X25519PublicKey.from_public_bytes(base64.b64decode(client_pub_b64))
    srv_priv = X25519PrivateKey.generate()
    shared = srv_priv.exchange(client_pub)
    aes_key = HKDF(
        algorithm=SHA256(),
        length=32,
        salt=None,
        info=cloud_advisor.HKDF_INFO,
    ).derive(shared)
    nonce = b"\x22" * 12
    aad = f"zhuoke-v2:{job_id}:{principal_id}:{env_tier}:{env_credits}".encode()
    ct = AESGCM(aes_key).encrypt(nonce, json.dumps(clear_payload).encode("utf-8"), aad)
    return {
        "aad_version": "v2",
        "actual_tier": env_tier,
        "settled_credits": env_credits,
        "ephemeral_server_pubkey_b64": base64.b64encode(
            srv_priv.public_key().public_bytes_raw()
        ).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }


def test_b31_byok_prompt_no_hardcoded_store_placeholder_and_think_attrs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B3.1 & Z-P2-07：无门店槽位提示不含 {{STORE_A}}；带属性 think 剥离通过；毒包仍拦截。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    viewer = _make_boss_viewer("t_wo57_b31")
    draft = _sample_signal_draft("overview")
    cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=viewer.tenant_id,
        byok_enabled=True,
        byok_provider="deepseek",
        byok_base_url="https://api.deepseek.com/v1",
        byok_model="deepseek-chat",
        cloud_sensitive_signal_waiver=False,
    )
    cloud_advisor.write_tenant_byok_secret(
        viewer.tenant_id, api_key="sk-wo57-byok-valid-key", config_dir=tmp_path
    )

    seen_prompts: list[str] = []

    def _ok_transport(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sys_p = str(body["messages"][0]["content"])
        seen_prompts.append(sys_p)
        payload = {
            "headline": "本期销售环比 {{F1}} 下滑，建议优先核查主力终端下单频次",
            "bullets": [
                "环比表现 {{F1}} 下滑，建议重点核查主力终端近期下单变化",
                "终端铺货 {{F2}} 建议结合主力品项核对陈列与动销",
            ],
        }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '<think lang="zh" mode="fast">内部推理不应该出现</think>'
                                + json.dumps(payload, ensure_ascii=False)
                            )
                        }
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(_ok_transport)) as cli:
        ok_res = cloud_advisor.run_byok_advisor_reply(
            viewer=viewer,
            authenticated_role="boss",
            lens_switched=False,
            cfg=cfg,
            local_draft=draft,
            intent="overview",
            config_dir=tmp_path,
            http_client=cli,
            resolver=lambda *_a, **_kw: [ip_address("93.184.216.34")],
        )

    assert len(seen_prompts) == 1
    assert "{{STORE_A}}" not in seen_prompts[0]
    assert "{{F1}}" in seen_prompts[0]
    assert ok_res.engine_mode == "byok_verified"
    assert "内部推理不应该出现" not in ok_res.reply
    assert "-6.2%" in "\n".join(ok_res.bullets) or "82.1%" in "\n".join(ok_res.bullets)

    # 毒化回放：未提供门店槽位时模型若擅自输出 {{STORE_A}}，出口门必须继续拦截
    def _poison_transport(_req: httpx.Request) -> httpx.Response:
        bad = {
            "headline": "建议优先跟进异常门店",
            "bullets": ["优先回访 {{STORE_A}} 核查断货原因"],
        }
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(bad, ensure_ascii=False)}}]},
        )

    with httpx.Client(transport=httpx.MockTransport(_poison_transport)) as cli:
        bad_res = cloud_advisor.run_byok_advisor_reply(
            viewer=viewer,
            authenticated_role="boss",
            lens_switched=False,
            cfg=cfg,
            local_draft=draft,
            intent="overview",
            config_dir=tmp_path,
            http_client=cli,
            resolver=lambda *_a, **_kw: [ip_address("93.184.216.34")],
        )

    assert bad_res.engine_mode == "deterministic"
    assert "自配大模型未生效" in bad_res.disclosure

    # 敏感意图未开 waiver 时必须明确披露原因
    waiver_blocked = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg,
        local_draft=_sample_signal_draft("margin_waterfall"),
        intent="margin_waterfall",
        config_dir=tmp_path,
    )
    assert waiver_blocked.engine_mode == "deterministic"
    assert "敏感信号脱敏外发授权" in waiver_blocked.disclosure


def test_b32_b33_cloud_v2_aad_plaintext_consistency_and_empty_reply_rejection() -> None:
    """B3.2 (Z-P1-12) & B3.3：v2 AAD 明文不一致拒收；空回包严禁标为 cloud_expert_verified。"""
    draft = _sample_signal_draft("overview")
    pkt, x_priv, lfm, lem = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft, viewer_role="boss", mode="expert", protocol_version=2
    )
    ctx = cloud_advisor._LocalJobContext(
        tenant_id="t_wo57_cloud",
        owner_user_id="boss_wo57",
        job_token_hash="h_wo57_v2",
        cloud_job_id="job_wo57_v2",
        mode="expert",
        x25519_priv=x_priv,
        packet=pkt,
        local_fact_map=lfm,
        local_entity_map=lem,
        local_draft=draft,
        viewer_role="boss",
        expires_at_epoch=9_999_999_999.0,
        principal_id="p_wo57",
    )

    valid_reply = {
        "headline": "本期销售环比 {{F1}} 下滑，建议优先核查主力终端下单频次",
        "diagnosis_claims": [
            {
                "fact_slot": "F1",
                "stated_direction": "down",
                "statement": "本期销售环比 {{F1}} 呈下滑趋势。",
            }
        ],
        "root_causes": [],
        "action_plan": [
            {
                "priority": "P1",
                "owner_role": "老板",
                "step": "先按主力终端逐店核对近期下单频次与陈列执行。",
            }
        ],
        "risk_warnings": [],
        "followups": [],
    }

    # 1) AAD 绑 expert/50，但明文篡改为 standard/20 -> 必须报 aad_plaintext_mismatch
    tampered_tier = _encrypt_reply_v2(
        pkt["client_x25519_pubkey_b64"],
        {"actual_tier": "standard", "settled_credits": 50, "reply": valid_reply},
        job_id="job_wo57_v2",
        principal_id="p_wo57",
        env_tier="expert",
        env_credits=50,
    )
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_t:
        cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx, envelope=tampered_tier, credits_charged=50, balance_credits=1950
        )
    assert exc_t.value.code == "aad_plaintext_mismatch"

    tampered_credits = _encrypt_reply_v2(
        pkt["client_x25519_pubkey_b64"],
        {"actual_tier": "expert", "settled_credits": 20, "reply": valid_reply},
        job_id="job_wo57_v2",
        principal_id="p_wo57",
        env_tier="expert",
        env_credits=50,
    )
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_c:
        cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx, envelope=tampered_credits, credits_charged=50, balance_credits=1950
        )
    assert exc_c.value.code == "aad_plaintext_mismatch"

    # 2) 空回包 reply={} 或纯空白 -> 严禁标为 cloud_expert_verified
    for empty_rep in ({}, {"headline": "   ", "diagnosis_claims": [], "action_plan": ["  "]}):
        env_empty = _encrypt_reply_v2(
            pkt["client_x25519_pubkey_b64"],
            {"actual_tier": "expert", "settled_credits": 50, "reply": empty_rep},
            job_id="job_wo57_v2",
            principal_id="p_wo57",
            env_tier="expert",
            env_credits=50,
        )
        fb = cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx, envelope=env_empty, credits_charged=50, balance_credits=1950
        )
        assert fb.engine_mode == "deterministic"
        if not empty_rep:
            assert "云端未返回有效分析内容" in fb.disclosure
        else:
            assert any(k in fb.disclosure for k in ("云端未返回有效分析内容", "云端复检未通过"))

    # 3) AAD 与明文一致且有实质分析 -> 正常通过 cloud_expert_verified
    env_ok = _encrypt_reply_v2(
        pkt["client_x25519_pubkey_b64"],
        {"actual_tier": "expert", "settled_credits": 50, "reply": valid_reply},
        job_id="job_wo57_v2",
        principal_id="p_wo57",
        env_tier="expert",
        env_credits=50,
    )
    ok_resp = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx, envelope=env_ok, credits_charged=50, balance_credits=1950
    )
    assert ok_resp.engine_mode == "cloud_expert_verified"
    assert ok_resp.cloud_actual_tier == "expert"
    assert ok_resp.cloud_credits_charged == 50


def test_b34_local_polish_q01_q04_precision_and_no_right_open_period_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3.4：修复 B 组 Q01（75单不跨逗号错绑退货）、Q04/Q10（1位vs2位百分比）与右开日期外发。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    # 1) Q01 合法候选：退货率 0.6%，一共 75 单、27 家店在卖，近30天铺货率 82.1%
    q01_rows = [
        {
            "period_start": "2026-12-01",
            "period_end": "2026-12-16",
            "as_of_date": "2026-12-15",
            "net_sales_cents": 24_898_770,
            "gross_sales_cents": 25_058_130,
            "returns_cents": 159_360,
            "return_rate_pct": 0.64,
            "valid_order_count": 75,
            "active_store_count": 27,
            "active_sku_count": 15,
            "distribution_rate_pct": 82.1,
            "distribution_window_days": 30,
        }
    ]
    q01_base = (
        "2026-12-01 ~ 2026-12-15：净销售 ¥248,987.70（销退 ¥1,593.60 / 0.6%），"
        "75 单 · 27 家店 · 近30天铺货率 82.1%（15 品动销）。"
    )
    q01_ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="本月卖了多少",
        polish_base_reply=q01_base,
        local_reply_suffix="",
        safe_tool_rows=q01_rows,
        pure_on_premise=False,
        pseudonymizer=None,
        egress_block_notice="",
        fact_bindings=ai_advisor._build_local_fact_bindings(
            q01_rows, entity="全盘", period_label="2026-12-01 ~ 2026-12-15"
        ),
    )
    q01_cand = (
        "2026-12-01 到 2026-12-15 净销售 ¥248,987.70（销退 ¥1,593.60，退货率 0.6%），"
        "一共 75 单、27 家店在卖，近30天铺货率 82.1%，共 15 品动销。"
    )
    assert ai_advisor._verify_advisor_polish(q01_cand, q01_ctx) is True

    # 对抗红线不退化："成本，5000 元" 仍阻断；同子句 "退货一共 75 单" 仍阻断
    assert verify_text("成本，5000 元", [{"return_amount": 5000}]).ok is False
    assert verify_text("退货一共 75 单", q01_rows).ok is False

    # 2) Q04/Q10：事实行 2 位小数 (71.43 / 33.66) vs 模板 1 位小数 (71.4 / 33.7)
    q04_rows = [
        {
            "period_start": "2026-12-01",
            "period_end": "2026-12-16",
            "as_of_date": "2026-12-15",
            "active_sku_count": 15,
            "overall_distribution_pct": 71.43,
            "top3_concentration_pct": 33.66,
            "warning_store_count": 3,
        }
    ]
    q04_base = (
        "本期共动销 15 个商品，整体铺货率 71.4%，TOP3 畅销品合计占比 33.7%，"
        "沉默与流失预警门店 3 家。"
    )
    q04_ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="top_products_customers",
        redacted_question="畅销品和铺货率",
        polish_base_reply=q04_base,
        local_reply_suffix="",
        safe_tool_rows=q04_rows,
        pure_on_premise=False,
        pseudonymizer=None,
        egress_block_notice="",
        fact_bindings=ai_advisor._build_local_fact_bindings(
            q04_rows, entity="全盘", period_label="2026-12-01 ~ 2026-12-15"
        ),
    )
    q04_cand = (
        "本期共有 15 个商品动销，整体铺货率 71.43%，TOP3 畅销品合计占比 33.66%，"
        "目前沉默与流失预警门店 3 家。"
    )
    assert ai_advisor._verify_advisor_polish(q04_cand, q04_ctx) is True

    # 杜撰百分比 71.9% 仍必须拒收
    q04_bad = q04_cand.replace("71.43%", "71.9%")
    assert ai_advisor._verify_advisor_polish(q04_bad, q04_ctx) is False

    # 3) maybe_polish_advisor_reply 发送给外部模型的 facts_json 不含右开 period_end
    captured_user_prompts: list[str] = []

    class _FakeGateway:
        def chat(self, messages: list[dict[str, str]], **_kwargs: Any) -> str:
            captured_user_prompts.append(messages[1]["content"])
            return q01_cand

    draft = _sample_signal_draft("overview")
    polished = ai_advisor.maybe_polish_advisor_reply(
        draft, q01_ctx, gateway=_FakeGateway(), authenticated_role="boss"  # type: ignore[arg-type]
    )
    assert polished.engine_mode == "llm_verified"
    assert len(captured_user_prompts) == 1
    assert "2026-12-16" not in captured_user_prompts[0]
    assert "period_end" not in captured_user_prompts[0]
    assert "2026-12-01 ~ 2026-12-15" in captured_user_prompts[0]
    # 确认 Decimal 断言未意外引入精度漂移
    assert Decimal("71.43") - Decimal("71.4") <= ai_advisor._POLISH_PCT_TOL
