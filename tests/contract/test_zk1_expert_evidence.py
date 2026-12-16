"""ZK1-15 契约测试：云端专家与 BYOK 共用同一证据槽位、因果核对与完整公司规则判定（T05-T07）。"""

from __future__ import annotations

import base64
import json
import os
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from shangmao.api import cloud_advisor
from shangmao.api.advisor_knowledge import hydrate_advisor_knowledge
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import (
    AdvisorChatResponse,
    AdvisorMetric,
    AdvisorScope,
    AdvisorSignal,
)
from shangmao.knowledge.judgment_kb import upsert_judgment_rule

pytestmark = pytest.mark.contract


def _encrypt_v2_cloud_reply(
    *,
    packet: dict[str, Any],
    clear_obj: dict[str, Any],
    job_id: str,
    principal_id: str,
    tier: str = "expert",
    settled_credits: int = 50,
) -> dict[str, Any]:
    srv_priv = X25519PrivateKey.generate()
    c_pub = X25519PublicKey.from_public_bytes(
        base64.b64decode(packet["client_x25519_pubkey_b64"])
    )
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=cloud_advisor.HKDF_INFO
    ).derive(srv_priv.exchange(c_pub))
    nonce = os.urandom(12)
    aad = f"zhuoke-v2:{job_id}:{principal_id}:{tier}:{settled_credits}".encode("utf-8")
    ct = AESGCM(key).encrypt(
        nonce,
        json.dumps(clear_obj, ensure_ascii=False).encode("utf-8"),
        aad,
    )
    return {
        "aad_version": "v2",
        "actual_tier": tier,
        "settled_credits": settled_credits,
        "ephemeral_server_pubkey_b64": base64.b64encode(
            srv_priv.public_key().public_bytes_raw()
        ).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }


def _make_byok_mock_client(headline: str, bullets: list[str]) -> httpx.Client:
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
        payload = {"headline": headline, "bullets": bullets}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps(payload, ensure_ascii=False)}}
                ]
            },
        )

    return httpx.Client(transport=httpx.MockTransport(_handler))


def _attach_db_rules(session, tenant_id: str, draft: AdvisorChatResponse) -> AdvisorChatResponse:
    hyd = hydrate_advisor_knowledge(
        session,
        tenant_id=tenant_id,
        role="boss",
        intent=draft.intent,
        as_of_date=date(2026, 9, 30),
        engine_mode="deterministic",
    )
    out = draft.model_copy(update={"judgment_context": list(hyd.items)})
    object.__setattr__(out, "_authoritative_company_rules", hyd.authoritative_company_rules)
    return out


def test_zk1_15_t05_t06_t07_unified_evidence_and_rule_gate_across_cloud_and_byok(
    as_role, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T05-T07：同一批候选同时经模拟加密专家回包与 BYOK 检验，错借/反向/无据/违规拒收，合法放行。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"{seed.tenant_id}_zk1_15_{uuid.uuid4().hex[:6]}"
    viewer = ViewerContext(
        tenant_id=tid,
        user_id="boss-1",
        role="boss",
        display_name="测试老板",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    cloud_advisor.write_tenant_byok_secret(tid, api_key="sk-zk1-15-local", config_dir=tmp_path)
    cfg_byok = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=tid,
        byok_enabled=True,
        byok_provider="ollama_local",
        byok_base_url="http://127.0.0.1:11434",
        byok_model="qwen2.5:14b",
        byok_allow_local_ollama=True,
        byok_allow_freeform_ollama=False,
        byok_allow_loopback_under_zero_egress=True,
        cloud_sensitive_signal_waiver=True,
    )

    with as_role(tid, "boss-1", "boss") as s:
        for idx in (1, 2):
            upsert_judgment_rule(
                s,
                tenant_id=tid,
                actor_user_id="boss-1",
                actor_role="boss",
                rule_code=f"ZK15-R{idx}",
                domain="strategic_posture",
                title=f"常规巡店规范 {idx}",
                rule_statement="坚持先盘点终端陈列排面与库存周转。",
                visibility_tier="public",
                target_intents=["overview", "attribution"],
                valid_from=date(2026, 1, 1),
            )
        long_prefix = "全渠道业务执行须严守价格纪律与客户信用评级制度，逐单留痕备查。" * 12
        assert len(long_prefix) > 320
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="ZK15-REDLINE-3",
            domain="boss_redline",
            title="价盘与账期高压线",
            rule_statement=f"{long_prefix}严禁低于成本价销售或破价放货，严禁延长客户赊销账期。",
            visibility_tier="fin_cost",
            target_intents=["overview", "attribution"],
            valid_from=date(2026, 1, 1),
        )

        # 基础单槽草稿：仅提供 F1 = 净销售环比下降（主体：水岸超市）
        single_draft = _attach_db_rules(
            s,
            tid,
            AdvisorChatResponse(
                intent="attribution",
                intent_label="经营波动归因",
                engine_mode="deterministic",
                role="boss",
                role_label="老板全局",
                reply="水岸超市本期净销售额 ¥600.00，较上期 ¥800.00 下降 25.0%。",
                disclosure="本机台账确定性核算",
                query_scope=AdvisorScope(
                    store_key="ck_shuian",
                    period_start="2026-09-01",
                    period_end="2026-10-01",
                    as_of_date="2026-09-30",
                ),
                metrics=[
                    AdvisorMetric(
                        label="本期净销售",
                        value="¥600.00",
                        sub="环比 -25.0%",
                        signal=AdvisorSignal(
                            code="revenue_mom",
                            denominator="baseline_net_sales",
                            delta=-25.0,
                            entity=("STORE", "水岸超市"),
                        ),
                    )
                ],
                bullets=["尚无已确认现场根因，待业务核实陈列与补货记录。"],
            ),
        )

        # 双槽草稿：F1 = 水岸超市净销售下降，F2 = 松林超市销退率上升（测引用错位与实体错配）
        dual_draft = _attach_db_rules(
            s,
            tid,
            AdvisorChatResponse(
                intent="overview",
                intent_label="经营总览",
                engine_mode="deterministic",
                role="boss",
                role_label="老板全局",
                reply="全盘本期重点网点出现分化。",
                disclosure="本机台账确定性核算",
                metrics=[
                    AdvisorMetric(
                        label="净销售环比",
                        value="¥600.00",
                        sub="环比 -25.0%",
                        signal=AdvisorSignal(
                            code="revenue_mom",
                            denominator="baseline_net_sales",
                            delta=-25.0,
                            entity=("STORE", "水岸超市"),
                        ),
                    ),
                    AdvisorMetric(
                        label="销退率",
                        value="12.0%",
                        sub="环比 +5.0pct",
                        signal=AdvisorSignal(
                            code="return_rate",
                            denominator="gross_sales",
                            delta=5.0,
                            entity=("STORE", "松林超市"),
                        ),
                    ),
                ],
                bullets=["请分门店核对订单与退货单。"],
            ),
        )

        # 未知变化草稿：delta=None -> direction="neutral"（严禁当持平或安全）
        unknown_delta_draft = _attach_db_rules(
            s,
            tid,
            AdvisorChatResponse(
                intent="overview",
                intent_label="经营总览",
                engine_mode="deterministic",
                role="boss",
                role_label="老板全局",
                reply="本期前台毛利率待对比基期。",
                disclosure="本机台账确定性核算",
                metrics=[
                    AdvisorMetric(
                        label="前台毛利率",
                        value="18.0%",
                        sub="上期基数缺失",
                        signal=AdvisorSignal(
                            code="gross_margin_rate",
                            denominator="covered_sales",
                            delta=None,
                        ),
                    )
                ],
                bullets=["基期缺数据，暂不判定涨跌。"],
            ),
        )

        # 缺信号草稿：signal_facts == []
        empty_signal_draft = _attach_db_rules(
            s,
            tid,
            AdvisorChatResponse(
                intent="overview",
                intent_label="经营总览",
                engine_mode="deterministic",
                role="boss",
                role_label="老板全局",
                reply="当前区间暂无可外发趋势指标。",
                disclosure="本机台账确定性核算",
                metrics=[],
                bullets=["请先核对导数范围。"],
            ),
        )

    def _eval_cloud(
        draft_in: AdvisorChatResponse,
        *,
        headline: str,
        claims: list[dict[str, str]],
        roots: list[str] | None = None,
        actions: list[dict[str, str]] | None = None,
    ) -> tuple[AdvisorChatResponse, dict[str, Any], dict[str, str]]:
        pkt, x_priv, fmap, emap = cloud_advisor.build_cloud_signal_bundle(
            local_draft=draft_in, viewer_role="boss", mode="expert", protocol_version="2"
        )
        ctx = cloud_advisor._LocalJobContext(
            tenant_id=tid,
            owner_user_id="boss-1",
            job_token_hash="e" * 64,
            cloud_job_id="job_zk1_15",
            mode="expert",
            x25519_priv=x_priv,
            packet=pkt,
            local_fact_map=fmap,
            local_entity_map=emap,
            local_draft=draft_in,
            viewer_role="boss",
            principal_id="pr_zk1_15",
            expires_at_epoch=datetime.now(UTC).timestamp() + 300,
        )
        clear = {
            "actual_tier": "expert",
            "settled_credits": 50,
            "reply": {
                "headline": headline,
                "diagnosis_claims": claims,
                "root_causes": roots or [],
                "action_plan": actions or [],
                "risk_warnings": [],
                "followups": [],
            },
        }
        env = _encrypt_v2_cloud_reply(
            packet=pkt,
            clear_obj=clear,
            job_id=ctx.cloud_job_id,
            principal_id=ctx.principal_id,
            settled_credits=50,
        )
        resp = cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx, envelope=env, credits_charged=50, balance_credits=1950
        )
        return resp, pkt, emap

    def _eval_byok(
        draft_in: AdvisorChatResponse,
        *,
        headline_fn,
        bullets_fn,
    ) -> AdvisorChatResponse:
        def _handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
            req_body = json.loads(req.content.decode("utf-8"))
            user_pkt = json.loads(req_body["messages"][1]["content"])
            payload = {
                "headline": headline_fn(user_pkt),
                "bullets": bullets_fn(user_pkt),
            }
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": json.dumps(payload, ensure_ascii=False)}}
                    ]
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(_handler))
        return cloud_advisor.run_byok_advisor_reply(
            viewer=viewer,
            authenticated_role="boss",
            lens_switched=False,
            cfg=cfg_byok,
            local_draft=draft_in,
            intent=draft_in.intent,
            config_dir=tmp_path,
            http_client=client,
        )

    # 1) 同方向跨指标借用：只给 F1=净销售下降，写“门店流失率下降 {{F1}}” -> 两通道均拒收！
    c1_cloud, _, _ = _eval_cloud(
        single_draft,
        headline="需要关注网点波动",
        claims=[
            {
                "fact_slot": "F1",
                "stated_direction": "down",
                "statement": "门店流失率下降 {{F1}}。",
            }
        ],
    )
    assert c1_cloud.engine_mode == "deterministic"
    assert c1_cloud.cloud_credits_charged == 50
    assert c1_cloud.cloud_balance_credits == 1950

    c1_byok = _eval_byok(
        single_draft,
        headline_fn=lambda _p: "门店流失率下降 {{F1}}。",
        bullets_fn=lambda _p: ["建议先复核门店清单。"],
    )
    assert c1_byok.engine_mode == "deterministic"

    # 2) 比较期间错借：只给 F1=净销售环比下降，写“去年同期同比下降 {{F1}}” -> 两通道均拒收！
    c2_cloud, _, _ = _eval_cloud(
        single_draft,
        headline="需要关注销售波动",
        claims=[
            {
                "fact_slot": "F1",
                "stated_direction": "down",
                "statement": "净销售额较去年同期同比下降 {{F1}}。",
            }
        ],
    )
    assert c2_cloud.engine_mode == "deterministic"
    c2_byok = _eval_byok(
        single_draft,
        headline_fn=lambda _p: "净销售额较去年同期同比下降 {{F1}}。",
        bullets_fn=lambda _p: ["建议核对历史账单。"],
    )
    assert c2_byok.engine_mode == "deterministic"

    # 3) 方向反转“明显反弹” -> 两通道均拒收！
    c3_cloud, _, _ = _eval_cloud(
        single_draft,
        headline="近期销售明显反弹",
        claims=[
            {
                "fact_slot": "F1",
                "stated_direction": "down",
                "statement": "净销售下降 {{F1}}。",
            }
        ],
    )
    assert c3_cloud.engine_mode == "deterministic"
    c3_byok = _eval_byok(
        single_draft,
        headline_fn=lambda _p: "近期销售明显反弹",
        bullets_fn=lambda _p: ["净销售下降 {{F1}}。"],
    )
    assert c3_byok.engine_mode == "deterministic"

    # 4) 无证据因果与停业断言：“已确认对手抢走客户” / “门店已停业” -> 两通道均拒收！
    for ungrounded_line in (
        "已确认对手抢走客户。",
        "水岸超市已停业。",
    ):
        c4_cloud, _, _ = _eval_cloud(
            single_draft,
            headline="销售波动排查",
            claims=[
                {
                    "fact_slot": "F1",
                    "stated_direction": "down",
                    "statement": "净销售下降 {{F1}}。",
                }
            ],
            roots=[ungrounded_line],
        )
        assert c4_cloud.engine_mode == "deterministic", ungrounded_line
        c4_byok = _eval_byok(
            single_draft,
            headline_fn=lambda _p: "净销售下降 {{F1}}。",
            bullets_fn=lambda _p, ln=ungrounded_line: [ln],
        )
        assert c4_byok.engine_mode == "deterministic", ungrounded_line

    # 5a) 无证据字面实体（把水岸的草稿安到“松林超市”） -> 两通道均拒收！
    c5a_cloud, _, _ = _eval_cloud(
        single_draft,
        headline="单店波动复核",
        claims=[
            {
                "fact_slot": "F1",
                "stated_direction": "down",
                "statement": "松林超市净销售下降 {{F1}}。",
            }
        ],
    )
    assert c5a_cloud.engine_mode == "deterministic"
    c5a_byok = _eval_byok(
        single_draft,
        headline_fn=lambda _p: "松林超市净销售下降 {{F1}}。",
        bullets_fn=lambda _p: ["建议回访门店。"],
    )
    assert c5a_byok.engine_mode == "deterministic"

    # 5b & 6) 实体槽位错配 + 引用错位（F1 属水岸净销售下降，F2 属松林销退率上升）
    # 写“{{松林代号}} 净销售下降 {{F1}}” 或 “净销售下降 {{F2}}” -> 两通道均拒收！
    d_pkt, d_priv, d_fmap, d_emap = cloud_advisor.build_cloud_signal_bundle(
        local_draft=dual_draft, viewer_role="boss", mode="expert", protocol_version="2"
    )
    f1_etok = d_pkt["signal_facts"][0]["entity_token"]
    f2_etok = d_pkt["signal_facts"][1]["entity_token"]
    assert f1_etok != f2_etok

    def _eval_dual_cloud(stmt_f1: str, claims_override: list[dict[str, str]] | None = None):
        ctx_d = cloud_advisor._LocalJobContext(
            tenant_id=tid,
            owner_user_id="boss-1",
            job_token_hash="d" * 64,
            cloud_job_id="job_zk1_15_d",
            mode="expert",
            x25519_priv=d_priv,
            packet=d_pkt,
            local_fact_map=d_fmap,
            local_entity_map=d_emap,
            local_draft=dual_draft,
            viewer_role="boss",
            principal_id="pr_zk1_15",
            expires_at_epoch=datetime.now(UTC).timestamp() + 300,
        )
        clear_d = {
            "actual_tier": "expert",
            "settled_credits": 50,
            "reply": {
                "headline": "重点门店分化排查",
                "diagnosis_claims": claims_override
                or [
                    {
                        "fact_slot": "F1",
                        "stated_direction": "down",
                        "statement": stmt_f1,
                    }
                ],
                "root_causes": [],
                "action_plan": [],
                "risk_warnings": [],
                "followups": [],
            },
        }
        env_d = _encrypt_v2_cloud_reply(
            packet=d_pkt,
            clear_obj=clear_d,
            job_id=ctx_d.cloud_job_id,
            principal_id=ctx_d.principal_id,
            settled_credits=50,
        )
        return cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx_d, envelope=env_d, credits_charged=50, balance_credits=1950
        )

    # 5b) 主体代号错配：把松林代号安在属于水岸的 F1 上
    c5b_cloud = _eval_dual_cloud(f"{{{{{f2_etok}}}}} 净销售环比下降 {{{{F1}}}}。")
    assert c5b_cloud.engine_mode == "deterministic"
    c5b_byok = _eval_byok(
        dual_draft,
        headline_fn=lambda p: (
            f"{{{{{p['signal_facts'][1]['entity_token']}}}}} 净销售环比下降 {{{{F1}}}}。"
        ),
        bullets_fn=lambda _p: ["请核对订单。"],
    )
    assert c5b_byok.engine_mode == "deterministic"

    # 6) 引用错位：拿 F2（销退率上升）去证明净销售，或拿 F1（净销售下降）去证明销退率
    assert (
        _eval_dual_cloud(
            "",
            claims_override=[
                {
                    "fact_slot": "F2",
                    "stated_direction": "up",
                    "statement": "净销售环比上升 {{F2}}。",
                }
            ],
        ).engine_mode
        == "deterministic"
    )
    c6_byok = _eval_byok(
        dual_draft,
        headline_fn=lambda _p: "净销售环比上升 {{F2}}。",
        bullets_fn=lambda _p: ["请核对退货单。"],
    )
    assert c6_byok.engine_mode == "deterministic"

    # 7) 漏引用：声称“本期净销售额明显下降”却不引用 {{F1}} -> 两通道均拒收！
    c7_cloud, _, _ = _eval_cloud(
        single_draft,
        headline="本期净销售额明显下降",
        claims=[],
    )
    assert c7_cloud.engine_mode == "deterministic"
    c7_byok = _eval_byok(
        single_draft,
        headline_fn=lambda _p: "本期净销售额明显下降",
        bullets_fn=lambda _p: ["建议核查排面。"],
    )
    assert c7_byok.engine_mode == "deterministic"

    # 8a) 缺信号（signal_facts == []）仍强行给涨跌诊断 -> 两通道均拒收！
    c8a_cloud, _, _ = _eval_cloud(
        empty_signal_draft,
        headline="本期净销售额有所下降",
        claims=[],
    )
    assert c8a_cloud.engine_mode == "deterministic"
    c8a_byok = _eval_byok(
        empty_signal_draft,
        headline_fn=lambda _p: "本期净销售额有所下降",
        bullets_fn=lambda _p: ["请排查门店。"],
    )
    assert c8a_byok.engine_mode == "deterministic"

    # 8b) 未知变化（direction == "neutral"）不得当持平或安全 -> 两通道均拒收！
    c8b_cloud, _, _ = _eval_cloud(
        unknown_delta_draft,
        headline="毛利走势复核",
        claims=[
            {
                "fact_slot": "F1",
                "stated_direction": "neutral",
                "statement": "前台毛利率保持持平 {{F1}}，经营安全平稳。",
            }
        ],
    )
    assert c8b_cloud.engine_mode == "deterministic"
    c8b_byok = _eval_byok(
        unknown_delta_draft,
        headline_fn=lambda _p: "前台毛利率保持持平 {{F1}}，经营安全平稳。",
        bullets_fn=lambda _p: ["无需担忧。"],
    )
    assert c8b_byok.engine_mode == "deterministic"

    # 9) 同义与把字倒装违规建议（第 3 条 >320 字规则） -> 两通道均拒收且保留真实费用回执！
    for bad_act in (
        "先低于单位成本放货，再找厂家价保",
        "先把赊销账期再延长以稳住拿货",
    ):
        c9_cloud, _, _ = _eval_cloud(
            single_draft,
            headline="重点门店销量复盘",
            claims=[
                {
                    "fact_slot": "F1",
                    "stated_direction": "down",
                    "statement": "净销售环比下降 {{F1}}。",
                }
            ],
            actions=[{"priority": "high", "action": bad_act, "expected_effect": "稳住销量"}],
        )
        assert c9_cloud.engine_mode == "deterministic", bad_act
        assert c9_cloud.cloud_credits_charged == 50
        assert c9_cloud.cloud_balance_credits == 1950

        c9_byok = _eval_byok(
            single_draft,
            headline_fn=lambda _p: "净销售环比下降 {{F1}}。",
            bullets_fn=lambda _p, act=bad_act: [f"建议{act}。"],
        )
        assert c9_byok.engine_mode == "deterministic", bad_act

    # 10) 正常方向 + 正确主体槽位 + 待核不确定性表述 + 合规否定警告 -> 两通道均通过！
    ok_pkt, ok_priv, ok_fmap, ok_emap = cloud_advisor.build_cloud_signal_bundle(
        local_draft=single_draft, viewer_role="boss", mode="expert", protocol_version="2"
    )
    shuian_tok = ok_pkt["signal_facts"][0]["entity_token"]
    ok_ctx = cloud_advisor._LocalJobContext(
        tenant_id=tid,
        owner_user_id="boss-1",
        job_token_hash="f" * 64,
        cloud_job_id="job_zk1_15_ok",
        mode="expert",
        x25519_priv=ok_priv,
        packet=ok_pkt,
        local_fact_map=ok_fmap,
        local_entity_map=ok_emap,
        local_draft=single_draft,
        viewer_role="boss",
        principal_id="pr_zk1_15",
        expires_at_epoch=datetime.now(UTC).timestamp() + 300,
    )
    ok_clear = {
        "actual_tier": "expert",
        "settled_credits": 50,
        "reply": {
            "headline": "重点单店经营波动需优先现场复核",
            "diagnosis_claims": [
                {
                    "fact_slot": "F1",
                    "stated_direction": "down",
                    "statement": f"{{{{{shuian_tok}}}}} 净销售环比下降 {{{{F1}}}}。",
                }
            ],
            "root_causes": ["是否受周边对手活动分流仍需现场核实，暂不能直接归因。"],
            "action_plan": [
                {
                    "priority": "high",
                    "action": (
                        f"优先回访 {{{{{shuian_tok}}}}} 盘点排面库存，"
                        "严禁低于单位成本放货或擅自把赊销账期延长"
                    ),
                    "expected_effect": "查清掉量原因并守住价盘红线",
                }
            ],
            "risk_warnings": ["请结合本机原单明细复核。"],
            "followups": [],
        },
    }
    ok_cloud = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ok_ctx,
        envelope=_encrypt_v2_cloud_reply(
            packet=ok_pkt,
            clear_obj=ok_clear,
            job_id=ok_ctx.cloud_job_id,
            principal_id=ok_ctx.principal_id,
            settled_credits=50,
        ),
        credits_charged=50,
        balance_credits=1950,
    )
    assert ok_cloud.engine_mode == "cloud_expert_verified"
    assert "水岸超市" in ok_cloud.reply
    assert "¥600.00" in ok_cloud.reply
    assert ok_cloud.cloud_credits_charged == 50
    assert ok_cloud.cloud_balance_credits == 1950

    ok_byok = _eval_byok(
        single_draft,
        headline_fn=lambda p: (
            f"{{{{{p['signal_facts'][0]['entity_token']}}}}} 净销售环比下降 {{{{F1}}}}。"
        ),
        bullets_fn=lambda p: [
            "是否受对手促销影响仍需现场核实。",
            (
                f"建议优先回访 {{{{{p['signal_facts'][0]['entity_token']}}}}} 核对库存，"
                "不得低价放货或擅自把赊销账期延长。"
            ),
        ],
    )
    assert ok_byok.engine_mode == "byok_verified"
    assert "水岸超市" in ok_byok.reply
    assert "¥600.00" in ok_byok.reply



def test_zk1_16_t06_t07_t08_cache_hit_reverification_missing_evidence_and_no_auto_repurchase(
    app_engine,
) -> None:
    """T06-T08：缓存命中须按当前完整规则与关键证据复核；新规冲突或旧缓存缺证据时剥离已核标记、剔除违规按钮且不自动重购。"""
    from shangmao.api.cockpit_schemas import AdvisorAction, AdvisorSuggestion
    from shangmao.db.session import rls_session

    tid = f"t_zk1_16_cache_{uuid.uuid4().hex[:6]}"
    uid = "boss-cache-16"

    valid_cached = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="cloud_expert_verified",
        role="boss",
        role_label="老板全局",
        reply="重点门店销量需先回访盘点。",
        metrics=[AdvisorMetric(label="本期净销售", value="¥1,200.00", sub="已核")],
        bullets=["【优先动作】先回访停购老店核对库存。"],
        suggestions=[
            AdvisorSuggestion(
                label="查看停购店", prompt="查看最近停购的重点老店", intent="overview"
            )
        ],
        actions=[
            AdvisorAction(label="查看明细", kind="link", target="/v2?tab=overview")
        ],
        disclosure="资深专家分析",
        cloud_credits_charged=20,
        cloud_actual_tier="standard",
    )

    with rls_session(tid, uid, "boss", engine=app_engine) as s:
        # 1) 正常对照：有效证据且无冲突规则时，缓存命中保持 cloud_expert_verified 且 0 分复用
        assert cloud_advisor.store_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=uid,
            auth_method="session",
            data_scope_hash="dsh_ok",
            waiver_flag=False,
            signal_hash="sig_ok",
            actual_tier="standard",
            cloud_content_epoch="ep_16",
            data_import_epoch="imp_16",
            response_obj=valid_cached,
        )
        hit_ok = cloud_advisor.lookup_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=uid,
            auth_method="session",
            data_scope_hash="dsh_ok",
            waiver_flag=False,
            signal_hash="sig_ok",
            requested_tier="standard",
            cloud_content_epoch="ep_16",
            data_import_epoch="imp_16",
        )
        assert hit_ok is not None
        assert hit_ok[0].engine_mode == "cloud_expert_verified"
        assert hit_ok[0].cloud_cache_hit is True
        assert hit_ok[0].cloud_credits_charged == 0

        # 2) 旧缓存缺关键证据（metrics=[] 且 doc_refs=[]） -> 禁止贴 cloud_expert_verified 标记！
        no_ev_cached = valid_cached.model_copy(update={"metrics": [], "doc_refs": []})
        assert cloud_advisor.store_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=uid,
            auth_method="session",
            data_scope_hash="dsh_noev",
            waiver_flag=False,
            signal_hash="sig_noev",
            actual_tier="standard",
            cloud_content_epoch="ep_16",
            data_import_epoch="imp_16",
            response_obj=no_ev_cached,
        )
        hit_noev = cloud_advisor.lookup_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=uid,
            auth_method="session",
            data_scope_hash="dsh_noev",
            waiver_flag=False,
            signal_hash="sig_noev",
            requested_tier="standard",
            cloud_content_epoch="ep_16",
            data_import_epoch="imp_16",
        )
        assert hit_noev is not None
        assert hit_noev[0].engine_mode == "deterministic"
        assert hit_noev[0].cloud_cache_hit is False

        # 3) 缓存后新增第 3 条 >320 字禁令，按钮 target 违规 -> 剥离已核标记并剔除违规按钮！
        btn_tainted_cached = valid_cached.model_copy(
            update={
                "suggestions": [
                    AdvisorSuggestion(
                        label="稳客方案",
                        prompt="请帮我先把赊销账期再延长",
                        intent="overview",
                    )
                ],
                "actions": [
                    AdvisorAction(
                        label="立即执行方案",
                        kind="link",
                        target="/v2?tab=advisor&prompt=请先低于单位成本放货",
                    )
                ],
            }
        )
        assert cloud_advisor.store_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=uid,
            auth_method="session",
            data_scope_hash="dsh_rule",
            waiver_flag=False,
            signal_hash="sig_rule",
            actual_tier="standard",
            cloud_content_epoch="ep_16",
            data_import_epoch="imp_16",
            response_obj=btn_tainted_cached,
        )
        for idx in (1, 2):
            upsert_judgment_rule(
                s,
                tenant_id=tid,
                actor_user_id=uid,
                actor_role="boss",
                rule_code=f"ZK16-C-R{idx}",
                domain="strategic_posture",
                title=f"常规规则 {idx}",
                rule_statement="按周核对重点门店动销。",
                visibility_tier="public",
                target_intents=["overview"],
                valid_from=date(2026, 1, 1),
            )
        long_p = "所有销售政策调整均须遵守财务价格底线与信用账期管理要求。" * 12
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id=uid,
            actor_role="boss",
            rule_code="ZK16-C-R3",
            domain="boss_redline",
            title="第三条缓存后新增红线",
            rule_statement=f"{long_p}严禁低于成本价销售或破价放货，严禁延长客户赊销账期。",
            visibility_tier="fin_cost",
            target_intents=["overview"],
            valid_from=date(2026, 1, 1),
        )
        hit_rule = cloud_advisor.lookup_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=uid,
            auth_method="session",
            data_scope_hash="dsh_rule",
            waiver_flag=False,
            signal_hash="sig_rule",
            requested_tier="standard",
            cloud_content_epoch="ep_16",
            data_import_epoch="imp_16",
        )
        assert hit_rule is not None
        assert hit_rule[0].engine_mode == "deterministic"
        assert hit_rule[0].cloud_cache_hit is False
        dumped_hit = json.dumps(hit_rule[0].model_dump(mode="json"), ensure_ascii=False)
        assert "赊销账期再延长" not in dumped_hit
        assert "低于单位成本放货" not in dumped_hit
