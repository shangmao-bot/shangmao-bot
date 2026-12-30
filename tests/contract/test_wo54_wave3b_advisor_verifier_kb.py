"""WO-54 Wave 3B 回归门禁：W5-01 ~ W5-08（AI 参谋/云端/BYOK/Verifier 2.0/知识库/远端智脑）。

全部使用合成数据与临时目录，不触碰生产数据或真实凭据。
"""

from __future__ import annotations

import base64
import json
import os
import stat
import uuid
from datetime import UTC, date, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.advisor_knowledge import hydrate_advisor_knowledge
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import (
    AdvisorChatResponse,
    AdvisorMetric,
    AdvisorSignal,
)
from shangmao.api.output_verifier import verify_advisor_output
from shangmao.db.session import rls_session
from shangmao.knowledge.judgment_kb import list_judgment_rules, upsert_judgment_rule
from shangmao.llm.verifier import verify_text
from shangmao.remote_brain import anonymizer
from shangmao.remote_brain.anonymizer import (
    RemoteBrainEgressError,
    RemoteBrainResponseError,
    _render_and_verify_template,
    verify_and_render_diagnosis_response,
)
from shangmao.remote_brain.bridge import build_anonymized_outlet_scoring_payload
from shangmao.security.egress import is_zero_egress_locked
from shangmao.v2_config.compiler import ConfigCandidate, compile_config, write_lock_file

pytestmark = pytest.mark.contract


def _viewer(tenant_id: str = "t_wo54") -> ViewerContext:
    return ViewerContext(
        tenant_id=tenant_id,
        user_id="u_boss_wo54",
        role="boss",
        auth_method="session",
        is_demo=False,
    )


def _cloud_cfg(tenant_id: str = "t_wo54") -> cloud_advisor.CloudAdvisorConfigRow:
    return cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=tenant_id,
        cloud_enabled=True,
        cloud_base_url="https://advisor.example.com",
        instance_id="inst_wo54",
        principal_id="pri_wo54",
        allowed_roles=("boss", "admin"),
        per_user_daily_credit_cap=200,
        byok_enabled=True,
        byok_provider="deepseek",
        byok_base_url="https://api.deepseek.com/v1",
        byok_model="deepseek-chat",
    )


def _draft() -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply="本期核心销售额同比下滑 12.5%，重点门店开单下滑明显。",
        metrics=[
            AdvisorMetric(
                label="销售额同比",
                value="¥128.40万",
                sub="同比 -12.5%",
                tone="bad",
                signal=AdvisorSignal(
                    code="revenue_yoy",
                    denominator="baseline_net_sales",
                    delta=-12.5,
                ),
            )
        ],
        bullets=["建议重点核查核心网点动销变化。"],
    )


def _write_pure_lock(config_dir: Path, tenant_id: str) -> None:
    tenant_dir = config_dir / "customers" / tenant_id
    tenant_dir.mkdir(parents=True, exist_ok=True)
    compiled = compile_config(
        tenant_id,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "pure_on_premise_template_only",
                "L1_security_and_safety_floor",
                "q_wo54_sec",
                signoff_owner="老板",
                evidence_ref="EV-WO54",
            )
        ],
        available_evidence_refs={"EV-WO54"},
        allowed_signoff_owners={"老板"},
    )
    write_lock_file(compiled, tenant_dir)


def test_w5_01_cloud_and_byok_all_entries_respect_v2_zero_egress_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = "tenant_wo54_lock"
    _write_pure_lock(tmp_path, tid)
    locked, reason = is_zero_egress_locked(tid, tmp_path)
    assert locked
    assert reason

    viewer = _viewer(tid)
    cfg = _cloud_cfg(tid)
    calls: list[str] = []

    def _forbid(_req: httpx.Request) -> httpx.Response:
        calls.append(str(_req.url))
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(_forbid))
    ok, code, _msg = cloud_advisor.evaluate_cloud_advisor_eligibility(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg,
        mode="expert",
        daily_used=0,
        intent="overview",
        config_dir=tmp_path,
    )
    assert not ok
    assert code == "zero_egress"

    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_ep:
        cloud_advisor.validate_and_pin_endpoint(
            "https://advisor.example.com",
            tenant_id=tid,
            config_dir=tmp_path,
            zero_egress=False,
            resolver=lambda _h, _p: [ip_address("93.184.216.34")],
        )
    assert exc_ep.value.code == "zero_egress_blocked"

    assert cloud_advisor.fetch_cloud_wallet(cfg, config_dir=tmp_path, http_client=client) is None
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_sub:
        cloud_advisor.submit_cloud_advisor_job(
            None,  # type: ignore[arg-type]
            viewer=viewer,
            cfg=cfg,
            local_draft=_draft(),
            mode="expert",
            config_dir=tmp_path,
            http_client=client,
        )
    assert exc_sub.value.code == "zero_egress_blocked"
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_poll:
        cloud_advisor.poll_cloud_advisor_job(
            None,  # type: ignore[arg-type]
            viewer=viewer,
            cfg=cfg,
            job_token="job-token-wo54-0123456789",
            config_dir=tmp_path,
            http_client=client,
        )
    assert exc_poll.value.code == "zero_egress_blocked"
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_act:
        cloud_advisor.activate_cloud_advisor(
            None,  # type: ignore[arg-type]
            tenant_id=tid,
            actor_user_id="u1",
            activation_code="A" * 20,
            cloud_base_url="https://advisor.example.com",
            consent_accepted=True,
            config_dir=tmp_path,
            http_client=client,
        )
    assert exc_act.value.code == "zero_egress_blocked"

    out_byok = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg,
        local_draft=_draft(),
        intent="overview",
        config_dir=tmp_path,
        http_client=client,
    )
    assert out_byok.engine_mode == "deterministic"
    assert "自配大模型未生效" in out_byok.disclosure
    test_res = cloud_advisor.test_byok_connection(
        tenant_id=tid,
        base_url="https://api.deepseek.com/v1",
        model="deepseek-chat",
        api_key="sk-wo54-test",
        config_dir=tmp_path,
        http_client=client,
    )
    assert test_res["ok"] is False
    assert calls == []

    # 正向对照：无 V2 锁的合法租户保持可用
    ok_open, code_open, _ = cloud_advisor.evaluate_cloud_advisor_eligibility(
        viewer=_viewer("tenant_wo54_open"),
        authenticated_role="boss",
        lens_switched=False,
        cfg=_cloud_cfg("tenant_wo54_open"),
        mode="expert",
        daily_used=0,
        intent="overview",
        config_dir=tmp_path,
    )
    assert ok_open
    assert code_open == "ok"
    norm, pinned, host, port, is_oll = cloud_advisor.validate_and_pin_endpoint(
        "https://advisor.example.com",
        zero_egress=False,
        resolver=lambda _h, _p: [ip_address("93.184.216.34")],
    )
    assert norm == "https://advisor.example.com"
    assert pinned == "93.184.216.34"
    assert host == "advisor.example.com"
    assert port == 443
    assert not is_oll


def test_w5_02_verifier_per_mille_multiple_code_and_polish_new_numbers() -> None:
    assert verify_text("占比千分之五。", [{"rate": 0.005}]).ok
    assert not verify_text("占比千分之五。", [{"net_sales_cents": 100}]).ok
    assert verify_text("占比千分之3.5。", [{"rate": 0.0035}]).ok
    assert verify_text("占比万分之三。", [{"rate": 0.0003}]).ok
    assert not verify_text("占比万分之三。", [{"qty": 3}]).ok

    assert verify_text("本期利润翻倍。", [{"change_pct": 100.0}]).ok
    assert verify_text("销量三倍。", [{"growth_multiple": 3}]).ok
    assert not verify_text("本期利润翻倍。", [{"net_sales_cents": 200}]).ok
    assert not verify_text("销量一倍。", [{"qty": 2}]).ok
    assert not verify_text("销量翻了四倍。", [{"qty": 4}]).ok

    # _RE_CODE 收紧：任意字母+数字前缀不再无条件豁免，已知短码仍放行
    assert not verify_text("金额 k999999 元。", []).ok
    assert not verify_text("版本 v100000。", []).ok
    assert not verify_text("编码 ZZ-123456。", []).ok
    assert verify_text(
        "按 L1 口径核对 SKU-001，净销售 200.00 元。", [{"net_sales_cents": 20000}]
    ).ok

    # 润色：拒绝候选新增未佐证数字；千分之/翻倍/一倍纳入模糊中文拦截
    base = "本期净销售 ¥10,000.00，共 12 单。"
    ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="本期卖了多少",
        polish_base_reply=base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "net_sales_cents": 1_000_000,
                "valid_order_count": 12,
                "unrelated_count": 77,
            }
        ],
        pure_on_premise=False,
    )
    assert ai_advisor._verify_advisor_polish(base + " 另加 99 元。", ctx) is False
    assert ai_advisor._verify_advisor_polish(base + " 利润翻倍。", ctx) is False
    assert ai_advisor._verify_advisor_polish(base + " 增长千分之五。", ctx) is False
    assert ai_advisor._verify_advisor_polish(base, ctx) is True
    for phrase in ("一切正常", "风险已解除", "经营非常健康", "全面健康", "无任何风险"):
        assert ai_advisor._FALSE_ALL_CLEAR_RE.search(phrase)


def test_w5_03_outlet_payload_inventory_and_reversal_cutoff(
    admin_engine, app_engine
) -> None:
    tid = f"t-w54-{uuid.uuid4().hex[:10]}"
    as_of = date(2026, 11, 30)
    with Session(admin_engine) as s, s.begin():
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, :cut, 'synth', :bh) RETURNING batch_id"
                ),
                {
                    "t": tid,
                    "cut": datetime(2026, 11, 30, 18, tzinfo=UTC),
                    "bh": f"wo54-{tid}",
                },
            ).scalar_one()
        )
        wh = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": tid},
            ).scalar_one()
        )
        pid = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, :sku, '合成测试饮品', 'rtd_beverage', 280)"
                    " RETURNING product_id"
                ),
                {"t": tid, "sku": f"SKU-{tid}"},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available)"
                " VALUES (:t, :d, :w, :p, 5, 0, 5),"
                "        (:t, :future, :w, :p, 0, 0, 0)"
            ),
            {
                "t": tid,
                "d": as_of,
                "future": as_of + timedelta(days=15),
                "w": wh,
                "p": pid,
            },
        )
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '合成测试门店', 'terminal') RETURNING customer_id"
                ),
                {"t": tid},
            ).scalar_one()
        )
        order_date = as_of - timedelta(days=20)
        oid = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at,"
                    "  billing_customer_id, delivery_store_id, batch_id,"
                    "  order_status, is_reversal)"
                    " VALUES (:t, :doc, :bd, :pa, :c, :c, :b, 'confirmed', FALSE)"
                    " RETURNING order_id"
                ),
                {
                    "t": tid,
                    "doc": f"SO-W54-{tid}",
                    "bd": order_date,
                    "pa": datetime(2026, 11, 10, 10, tzinfo=UTC),
                    "c": cid,
                    "b": bid,
                },
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                " VALUES (:t, :o, :p, '箱', 2, 4800, '瓶', 24, 280)"
            ),
            {"t": tid, "o": oid, "p": pid},
        )
        rev_id = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at,"
                    "  billing_customer_id, delivery_store_id, batch_id,"
                    "  order_status, is_reversal, original_doc_id)"
                    " VALUES (:t, :doc, :bd, :pa, :c, :c, :b,"
                    "  'confirmed', TRUE, :orig) RETURNING order_id"
                ),
                {
                    "t": tid,
                    "doc": f"REV-W54-{tid}",
                    "bd": as_of + timedelta(days=5),
                    "pa": datetime(2026, 12, 5, 10, tzinfo=UTC),
                    "c": cid,
                    "b": bid,
                    "orig": oid,
                },
            ).scalar_one()
        )

    with rls_session(tid, "boss-1", "boss", engine=app_engine) as rs:
        payload, _anon, _oos, _has_amap = build_anonymized_outlet_scoring_payload(
            rs, tid, as_of
        )
        assert payload["products"][0]["stock_state"] == "available"
        assert len(payload["store_sku_facts"]) == 1

    # 红冲单发生在截数日之后，不得穿越回过去抹掉截数日之前的有效销售
    with Session(admin_engine) as s, s.begin():
        s.execute(
            text("UPDATE std_sales_orders SET business_date = :d WHERE order_id = :rid"),
            {"d": as_of - timedelta(days=1), "rid": rev_id},
        )
    with rls_session(tid, "boss-1", "boss", engine=app_engine) as rs:
        payload2, _anon2, _oos2, _has_amap2 = build_anonymized_outlet_scoring_payload(
            rs, tid, as_of
        )
        assert payload2["store_sku_facts"] == []


def test_w5_04_remote_diagnosis_enum_and_healthy_label_are_authoritative() -> None:
    slots = {
        "days_since_last": 30,
        "median_cycle_days": 14,
        "ar_overdue_bucket": "none",
    }
    with pytest.raises(RemoteBrainResponseError):
        _render_and_verify_template(
            "diag_summary_churn_credit_ar",
            slots,
            trusted_facts={
                "days_since_last": 30,
                "median_cycle_days": 14,
                "ar_overdue_bucket": "gt_60d",
            },
            label="反例枚举篡改",
        )
    rendered = _render_and_verify_template(
        "diag_summary_churn_credit_ar",
        slots,
        trusted_facts={
            "days_since_last": 30,
            "median_cycle_days": 14,
            "ar_overdue_bucket": "none",
        },
        label="正向枚举一致",
    )
    assert rendered

    with pytest.raises(RemoteBrainResponseError):
        verify_and_render_diagnosis_response(
            {
                "diagnosis_label_key": "diag_label_bleed_healthy",
                "summary_template_key": "diag_summary_bleed_healthy",
                "summary_slots": {},
            },
            local_evidence={"ar_overdue_bucket": "31_60d"},
        )
    with pytest.raises(RemoteBrainResponseError):
        verify_and_render_diagnosis_response(
            {
                "diagnosis_label_key": "diag_label_bleed_healthy",
                "summary_template_key": "diag_summary_bleed_healthy",
                "summary_slots": {},
            },
            local_evidence={"ar_overdue_bucket": "none", "safety_floor_count": 2},
        )
    ok = verify_and_render_diagnosis_response(
        {
            "diagnosis_label_key": "diag_label_bleed_healthy",
            "summary_template_key": "diag_summary_bleed_healthy",
            "summary_slots": {},
        },
        local_evidence={
            "ar_overdue_bucket": "none",
            "safety_floor_count": 0,
            "unclaimed_promo_expiring_count": 0,
            "expiry_risk_sku_count": 0,
            "l1_count": 0,
            "l2_count": 0,
            "l3_count": 0,
            "negative_margin_sku_count": 0,
        },
    )
    assert ok["summary_text"]


def _encrypt_cloud_reply(
    packet: dict[str, Any], clear_obj: dict[str, Any], job_id: str
) -> dict[str, str]:
    srv_priv = X25519PrivateKey.generate()
    c_pub = X25519PublicKey.from_public_bytes(
        base64.b64decode(packet["client_x25519_pubkey_b64"])
    )
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=cloud_advisor.HKDF_INFO
    ).derive(srv_priv.exchange(c_pub))
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(
        nonce,
        json.dumps(clear_obj, ensure_ascii=False).encode("utf-8"),
        f"zhuoke-v1:{job_id}".encode(),
    )
    return {
        "ephemeral_server_pubkey_b64": base64.b64encode(
            srv_priv.public_key().public_bytes_raw()
        ).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }


def _cloud_ctx(draft: AdvisorChatResponse):
    packet, x_priv, fact_map, entity_map = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft, viewer_role="boss", mode="expert"
    )
    ctx = cloud_advisor._LocalJobContext(
        tenant_id="t_wo54_cloud",
        owner_user_id="u_boss_wo54",
        job_token_hash="w54" * 20,
        cloud_job_id="job-w54",
        mode="expert",
        x25519_priv=x_priv,
        packet=packet,
        local_fact_map=fact_map,
        local_entity_map=entity_map,
        local_draft=draft,
        viewer_role="boss",
        expires_at_epoch=9_999_999_999.0,
    )
    return packet, ctx


def test_w5_05_cloud_and_byok_false_all_clear_and_direction_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    draft = _draft()
    packet, ctx = _cloud_ctx(draft)

    def _assemble(reply_obj: dict[str, Any]) -> AdvisorChatResponse:
        env = _encrypt_cloud_reply(
            packet,
            {"actual_tier": "expert", "settled_credits": 50, "reply": reply_obj},
            ctx.cloud_job_id,
        )
        return cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx, envelope=env, credits_charged=50, balance_credits=950
        )

    base_reply = {
        "headline": "请先复核销售账。",
        "diagnosis_claims": [],
        "root_causes": [],
        "action_plan": [],
        "risk_warnings": [],
        "followups": [],
    }
    false_clear = dict(base_reply, headline="一切正常，无需处理。")
    assert _assemble(false_clear).engine_mode == "deterministic"
    bad_dir = dict(
        base_reply,
        action_plan=[
            {"priority": "high", "action": "销售额明显上涨", "expected_effect": "继续观察"}
        ],
    )
    assert _assemble(bad_dir).engine_mode == "deterministic"
    good = _assemble(
        dict(
            base_reply,
            action_plan=[
                {"priority": "high", "action": "先核对门店下单记录", "expected_effect": "稳住盘面"}
            ],
        )
    )
    assert good.engine_mode == "cloud_expert_verified"

    # BYOK：虚假全清与涨跌方向不一致均必须回退本地草稿
    viewer = _viewer("t_wo54_byok")
    cloud_advisor.write_tenant_byok_secret(
        viewer.tenant_id, api_key="sk-wo54-byok-secret", config_dir=tmp_path
    )

    def _byok_client(headline: str, bullet: str) -> httpx.Client:
        def _handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(
                    {"headline": headline, "bullets": [bullet]}, ensure_ascii=False
                )}}]},
            )

        return httpx.Client(transport=httpx.MockTransport(_handler))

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
    for headline, bullet in (
        ("一切正常，无需处理。", "风险已解除。"),
        ("净销售额明显上涨", "继续加码投入。"),
    ):
        out_bad = cloud_advisor.run_byok_advisor_reply(
            viewer=viewer,
            authenticated_role="boss",
            lens_switched=False,
            cfg=cfg_oll,
            local_draft=draft,
            intent="overview",
            config_dir=tmp_path,
            http_client=_byok_client(headline, bullet),
        )
        assert out_bad.engine_mode == "deterministic"
    out_ok = cloud_advisor.run_byok_advisor_reply(
        viewer=viewer,
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_oll,
        local_draft=draft,
        intent="overview",
        config_dir=tmp_path,
        http_client=_byok_client("建议一户一策稳妥跟进。", "先回访重点门店。"),
    )
    assert out_ok.engine_mode == "byok_verified"


def test_w5_06_knowledge_scope_alignment_and_full_authoritative_rules(
    as_role, seed
) -> None:
    t = seed.tenant_id
    aod = date(2026, 10, 31)
    store_key = "STORE-W54"
    sku_key = "SKU-W54"
    with as_role(t, "boss-1", "boss") as s:
        company_codes = ["W54-COMP-1", "W54-COMP-2", "W54-COMP-3"]
        for idx, code in enumerate(company_codes, start=1):
            upsert_judgment_rule(
                s,
                tenant_id=t,
                actor_user_id="boss-1",
                actor_role="boss",
                rule_code=code,
                domain="strategic_posture",
                title=f"公司全盘规矩 {idx}",
                rule_statement=f"公司全盘第 {idx} 条经营节奏规矩，须按全盘口径执行。",
                visibility_tier="public",
                target_intents=["overview"],
                valid_from=date(2026, 1, 1),
            )
        upsert_judgment_rule(
            s,
            tenant_id=t,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="W54-COMP-BAN",
            domain="customer_tier_credit",
            title="公司账期红线",
            rule_statement="禁止额外延长赊销账期，须财务先核对应收回款计划。",
            visibility_tier="fin_cost",
            target_intents=["overview"],
            valid_from=date(2026, 1, 1),
        )
        upsert_judgment_rule(
            s,
            tenant_id=t,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="W54-CAT-COLD",
            domain="strategic_posture",
            title="低温乳品专线规矩",
            rule_statement="低温乳品品类专线仅按冷链日配节奏补货，不套全公司阈值。",
            visibility_tier="public",
            scope_type="category",
            scope_value="低温乳品",
            target_intents=["overview"],
            valid_from=date(2026, 1, 1),
        )
        upsert_judgment_rule(
            s,
            tenant_id=t,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="W54-STORE-RULE",
            domain="strategic_posture",
            title="指定门店专线规矩",
            rule_statement="该门店专属拜访节奏规矩，仅适用于本门店范围。",
            visibility_tier="public",
            scope_type="customer",
            scope_value=store_key,
            target_intents=["overview"],
            valid_from=date(2026, 1, 1),
        )
        upsert_judgment_rule(
            s,
            tenant_id=t,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="W54-SKU-RULE",
            domain="product_role",
            title="指定单品规矩",
            rule_statement="该单品专属补货与陈列规矩，仅适用于该单品范围。",
            visibility_tier="public",
            scope_type="sku",
            scope_value=sku_key,
            target_intents=["overview"],
            valid_from=date(2026, 1, 1),
        )

        company_rules = list_judgment_rules(
            s, t, "boss", intent="overview", as_of_date=aod
        )
        assert {r.rule_code for r in company_rules} == {
            *company_codes,
            "W54-COMP-BAN",
        }
        cat_rules = list_judgment_rules(
            s, t, "boss", intent="overview", as_of_date=aod, category="低温乳品"
        )
        assert [r.rule_code for r in cat_rules] == ["W54-CAT-COLD"]
        store_rules = list_judgment_rules(
            s, t, "boss", intent="overview", as_of_date=aod, store_id=store_key
        )
        assert [r.rule_code for r in store_rules] == ["W54-STORE-RULE"]
        sku_rules = list_judgment_rules(
            s, t, "boss", intent="overview", as_of_date=aod, sku_id=sku_key
        )
        assert [r.rule_code for r in sku_rules] == ["W54-SKU-RULE"]

        hyd_company = hydrate_advisor_knowledge(
            s,
            tenant_id=t,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="local_deterministic",
        )
        displayed = [it for it in hyd_company.items if it.kind == "company_rule"]
        assert len(displayed) <= 2
        auth_refs = {it.source_ref for it in hyd_company.authoritative_company_rules}
        assert "judgment_rule:W54-COMP-BAN" in auth_refs
        assert "judgment_rule:W54-COMP-3" in auth_refs
        assert "judgment_rule:W54-CAT-COLD" not in auth_refs

        hyd_cat = hydrate_advisor_knowledge(
            s,
            tenant_id=t,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="local_deterministic",
            category="低温乳品",
            restricted_scope=True,
        )
        # 展示与数值阈值检核严格限定在品类切片内，不串入公司整体数值规则
        cat_displayed = [it.source_ref for it in hyd_cat.items if it.kind == "company_rule"]
        assert cat_displayed == ["judgment_rule:W54-CAT-COLD"]
        # P1-#18：全公司级权威红线禁令在局部品类切片查询下仍须保留进 authoritative_company_rules
        cat_auth_refs = {it.source_ref for it in hyd_cat.authoritative_company_rules}
        assert "judgment_rule:W54-CAT-COLD" in cat_auth_refs
        assert "judgment_rule:W54-COMP-BAN" in cat_auth_refs

        cat_ban_violation = AdvisorChatResponse(
            intent="overview",
            intent_label="经营总览",
            engine_mode="cloud_expert_verified",
            role="boss",
            role_label="老板全局",
            reply="针对低温乳品建议延长赊销账期冲量。",
            bullets=[],
            judgment_context=list(hyd_cat.items),
        )
        with pytest.raises(PermissionError):
            verify_advisor_output(
                cat_ban_violation,
                viewer_role="boss",
                effective_role="boss",
                authoritative_company_rules=hyd_cat.authoritative_company_rules,
            )

        response = AdvisorChatResponse(
            intent="overview",
            intent_label="经营总览",
            engine_mode="cloud_expert_verified",
            role="boss",
            role_label="老板全局",
            reply="建议立即延长赊销账期以冲量。",
            bullets=[],
            judgment_context=list(displayed),
        )
        with pytest.raises(PermissionError):
            verify_advisor_output(
                response,
                viewer_role="boss",
                effective_role="boss",
                authoritative_company_rules=hyd_company.authoritative_company_rules,
            )
        safe_response = response.model_copy(update={"reply": "建议按公司规矩核对回款。"})
        verify_advisor_output(
            safe_response,
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=hyd_company.authoritative_company_rules,
        )


def test_w5_07_byok_secret_encrypted_at_rest_and_legacy_upgrade(tmp_path: Path) -> None:
    tid = "tenant_wo54_byok"
    key = "sk-wo54-super-secret-9999"
    fp = cloud_advisor.write_tenant_byok_secret(tid, api_key=key, config_dir=tmp_path)
    assert fp == "****9999"
    secret_path = tmp_path / "byok" / f"{tid}.json"
    raw_text = secret_path.read_text(encoding="utf-8")
    assert key not in raw_text
    assert '"api_key"' not in raw_text
    envelope = json.loads(raw_text)
    assert envelope["version"] == 2
    assert envelope["alg"] == "AES-256-GCM"
    assert envelope["tenant_id"] == tid
    assert set(envelope) == {"version", "alg", "tenant_id", "nonce_b64", "ct_b64"}
    assert len(base64.b64decode(envelope["nonce_b64"])) == 12
    master = tmp_path / "byok" / ".master.key"
    assert master.exists()
    assert stat.S_IMODE(os.stat(master).st_mode) == 0o600
    assert cloud_advisor.read_tenant_byok_secret(tid, config_dir=tmp_path) == key

    # 篡改认证密文必须 Fail-Closed
    tampered = dict(envelope)
    ct = bytearray(base64.b64decode(tampered["ct_b64"]))
    ct[0] ^= 0xFF
    tampered["ct_b64"] = base64.b64encode(bytes(ct)).decode("ascii")
    secret_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(cloud_advisor.CloudAdvisorError):
        cloud_advisor.read_tenant_byok_secret(tid, config_dir=tmp_path)

    # 历史 v1 明文文件：读取后立刻原子升级为 v2 加密文件
    legacy_tid = "tenant_wo54_legacy"
    legacy_path = tmp_path / "byok" / f"{legacy_tid}.json"
    legacy_path.write_text(
        json.dumps({"tenant_id": legacy_tid, "api_key": "sk-legacy-1111"}),
        encoding="utf-8",
    )
    os.chmod(legacy_path, 0o600)
    assert (
        cloud_advisor.read_tenant_byok_secret(legacy_tid, config_dir=tmp_path)
        == "sk-legacy-1111"
    )
    upgraded = legacy_path.read_text(encoding="utf-8")
    assert "sk-legacy-1111" not in upgraded
    assert '"api_key"' not in upgraded
    upgraded_obj = json.loads(upgraded)
    assert upgraded_obj["version"] == 2
    assert upgraded_obj["tenant_id"] == legacy_tid


def test_w5_08_frozen_contract_hash_enforced_at_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = anonymizer.verify_frozen_contract_hash()
    assert len(sha) == 64

    monkeypatch.setattr(anonymizer, "CONTRACT_SHA256_PATH", tmp_path / "missing.sha256")
    anonymizer.load_frozen_contract_schema.cache_clear()
    with pytest.raises(RemoteBrainEgressError):
        anonymizer.load_frozen_contract_schema()
    with pytest.raises(RemoteBrainEgressError):
        anonymizer.validate_remote_brain_outbound(
            {}, model_name="OutletScoringRequest"
        )

    bad_sha = tmp_path / "bad.sha256"
    bad_sha.write_text("deadbeef" * 8, encoding="utf-8")
    monkeypatch.setattr(anonymizer, "CONTRACT_SHA256_PATH", bad_sha)
    with pytest.raises(RemoteBrainEgressError):
        anonymizer.verify_frozen_contract_hash()
    with pytest.raises(RemoteBrainEgressError):
        anonymizer.validate_remote_brain_outbound(
            {}, model_name="OutletScoringRequest"
        )


def test_audit_w5_02_polish_rejects_fabricated_numbers_near_cents_and_verifier_half_multiple() -> (
    None
):
    """独立审计补修：_POLISH_MONEY_TOL=0.01 防 ±50 幻觉；1.5/0.5 倍不夹 2 倍；保留证据单号。"""
    # 1) cents=10000（100元）时，模型凭空编造“50家门店”绝不可靠 ±50 容差混过
    pctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="sales",
        redacted_question="本期销售如何",
        polish_base_reply="本期净销 100.00 元。",
        safe_tool_rows=[{"net_sales_cents": 10000}],
        local_reply_suffix="",
        pure_on_premise=False,
    )
    assert ai_advisor._verify_advisor_polish("本期净销 100.00 元，新增 50 家门店。", pctx) is False

    # 2) 证据含 100%（2倍），但模型胡说 1.5倍 / 0.5倍 绝不能静默夹成 2 倍放行
    res_15 = verify_text("本月销量达到1.5倍", [{"growth_pct": 100}], strict_bare_numbers=True)
    assert res_15.ok is False
    res_05 = verify_text("本月销量仅为0.5倍", [{"growth_pct": 100}], strict_bare_numbers=True)
    assert res_05.ok is False

    # 3) 证据中原样存在的复合单号（如 O2O-MENU-20261114-21）不得被 O2O 前缀部分吞噬误报裸数字
    res_doc = verify_text(
        "已核对单据 O2O-MENU-20261114-21 与 O2O-MENU-20261114-31。",
        [{"evidence_refs": ["O2O-MENU-20261114-21", "O2O-MENU-20261114-31"]}],
        strict_bare_numbers=True,
    )
    assert res_doc.ok is True, res_doc.unverified


def test_p4_p1_14_15_root_lock_local_polish_and_ollama_dual_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-#14/#15 + Ollama 结构化锁：根目录锁生效、本地润色与中央门禁对齐、双锁叠加仍禁 Ollama。"""
    from shangmao.security.egress import check_zero_egress_status

    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = "tenant_p4_root_lock"

    # 1) P1-#14：根目录 <config_root>/effective_config.lock.yaml 必须触发 is_zero_egress_locked
    root_dir = tmp_path / "root_case"
    root_dir.mkdir()
    compiled = compile_config(
        tid,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "pure_on_premise_template_only",
                "L1_security_and_safety_floor",
                "q_p4_root",
                signoff_owner="老板",
                evidence_ref="EV-P4-ROOT",
            )
        ],
        available_evidence_refs={"EV-P4-ROOT"},
        allowed_signoff_owners={"老板"},
    )
    write_lock_file(compiled, root_dir)
    st = check_zero_egress_status(tid, root_dir)
    assert st.locked is True
    assert st.tenant_v2_locked is True
    assert st.global_env_locked is False
    locked, _ = is_zero_egress_locked(tid, root_dir)
    assert locked is True

    # 2) 双锁叠加（SMB_ZERO_EGRESS=1 + 租户 pure_on_premise 锁）：绝不允许豁免本机 Ollama
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    st_both = check_zero_egress_status(tid, root_dir)
    assert st_both.global_env_locked is True
    assert st_both.tenant_v2_locked is True
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_oll:
        cloud_advisor.validate_and_pin_endpoint(
            "http://127.0.0.1:11434",
            allow_local_ollama=True,
            allow_loopback_under_zero_egress=True,
            tenant_id=tid,
            config_dir=root_dir,
        )
    assert exc_oll.value.code == "zero_egress_blocked"

    # 对照：仅 SMB_ZERO_EGRESS=1 且无租户 V2 锁时，显式授权本机 Ollama 仍可豁免
    open_dir = tmp_path / "open_case"
    open_dir.mkdir()
    norm_oll, pinned_oll, _, port_oll, is_oll = cloud_advisor.validate_and_pin_endpoint(
        "http://127.0.0.1:11434",
        allow_local_ollama=True,
        allow_loopback_under_zero_egress=True,
        tenant_id="tenant_p4_open",
        config_dir=open_dir,
    )
    assert is_oll is True
    assert norm_oll == "http://127.0.0.1:11434"
    assert pinned_oll == "127.0.0.1"
    assert port_oll == 11434

    # 3) P1-#15：_load_runtime_strict 对缺锁租户目录与损坏 YAML 均 Fail-Closed（与中央门禁一致）
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    missing_dir = tmp_path / "missing_lock_case"
    (missing_dir / "customers" / "tenant_missing").mkdir(parents=True)
    rt_m, blocked_m, notice_m = ai_advisor._load_runtime_strict(missing_dir, "tenant_missing")
    assert rt_m is None
    assert blocked_m is True
    assert notice_m

    corrupt_dir = tmp_path / "corrupt_yaml_case"
    (corrupt_dir / "customers" / "tenant_bad_yaml").mkdir(parents=True)
    (corrupt_dir / "customers" / "tenant_bad_yaml" / "effective_config.lock.yaml").write_text(
        "{{{broken: [yaml", encoding="utf-8"
    )
    rt_c, blocked_c, notice_c = ai_advisor._load_runtime_strict(corrupt_dir, "tenant_bad_yaml")
    assert rt_c is None
    assert blocked_c is True
    assert notice_c


def test_p4_p1_16_17_false_all_clear_directions_remote_masking_and_fan_liang_fan() -> None:
    """P1-#16/#17 + 翻两番语义：假安全措辞、涨跌近义词、远端矛盾模板与 2^N 倍数全覆盖。"""
    # 1) P1-#16：扩展假一切正常措辞全部命中
    for phrase in (
        "无风险",
        "没有风险",
        "没有任何预警",
        "预警已解除",
        "经营状况良好",
        "一切良好",
        "总体良好",
        "运行良好",
        "风险已消除",
        "暂无异常",
        "未见异常",
        "并无异常",
        "没有异常",
        "无需干预",
        "无需担忧",
    ):
        assert ai_advisor._FALSE_ALL_CLEAR_RE.search(phrase), f"未命中假安全措辞: {phrase!r}"

    # 方向近义词同步覆盖云端与 BYOK
    for up_word in ("提升", "走强", "好转", "回暖", "改善", "大涨", "上扬", "拉升", "扩增"):
        assert cloud_advisor._DIRECTION_PATTERNS["up"].search(up_word), up_word
    for down_word in ("降低", "走弱", "下行", "缩水", "跳水", "骤降", "收窄", "疲软", "大跌"):
        assert cloud_advisor._DIRECTION_PATTERNS["down"].search(down_word), down_word

    # 2) P1-#17：远端诊断不得用非 _healthy 后缀模板掩盖账龄/退货/安全带红线
    churn_contradict = {
        "diagnosis_label_key": "diag_label_churn_competitor_or_relation",
        "summary_template_key": "diag_summary_churn_competitor",
        "summary_slots": {"days_since_last": 45, "median_cycle_days": 14},
        "matched_counter_examples": [],
        "boss_options": [],
        "followup_template_key": "followup_check_store_reorder_14d",
    }
    with pytest.raises(RemoteBrainResponseError, match="矛盾"):
        verify_and_render_diagnosis_response(
            churn_contradict,
            local_evidence={
                "days_since_last": 45,
                "median_cycle_days": 14,
                "ar_overdue_bucket": "gt_60d",
            },
        )
    with pytest.raises(RemoteBrainResponseError, match="矛盾"):
        verify_and_render_diagnosis_response(
            churn_contradict,
            local_evidence={
                "days_since_last": 45,
                "median_cycle_days": 14,
                "recent_return_rate_band": "severe_gt_10pct",
            },
        )
    bleed_contradict = {
        "diagnosis_label_key": "diag_label_bleed_margin_drift",
        "summary_template_key": "diag_summary_bleed_margin_drift",
        "summary_slots": {"margin_band": "low", "margin_trend_band": "mild_drop"},
        "matched_counter_examples": [],
        "boss_options": [],
        "followup_template_key": "followup_check_safety_floor_7d",
    }
    with pytest.raises(RemoteBrainResponseError, match="暂未触发紧急安全带"):
        verify_and_render_diagnosis_response(
            bleed_contradict,
            local_evidence={
                "margin_band": "low",
                "margin_trend_band": "mild_drop",
                "safety_floor_count": 2,
            },
        )
    # 存在本地风险时，建议 opt_keep_routine_monitor_act（无需额外干预）亦须拦截
    keep_routine_bad = {
        "diagnosis_label_key": "diag_label_bleed_cash_emergency",
        "summary_template_key": "diag_summary_bleed_cash_emergency",
        "summary_slots": {"safety_floor_count": 2, "ar_overdue_bucket": "gt_60d"},
        "matched_counter_examples": [],
        "boss_options": [
            {
                "option_id": "opt_1",
                "owner_role": "boss",
                "action_template_key": "opt_keep_routine_monitor_act",
                "tradeoff_template_key": "opt_keep_routine_monitor_tradeoff",
                "slots": {},
            }
        ],
        "followup_template_key": "followup_check_safety_floor_7d",
    }
    with pytest.raises(RemoteBrainResponseError, match="无需干预"):
        verify_and_render_diagnosis_response(
            keep_routine_bad,
            local_evidence={"safety_floor_count": 2, "ar_overdue_bucket": "gt_60d"},
        )

    # 3) 伴随修复：中文“翻两番”严格为 2^2 = 4 倍（而非 3 倍），“翻三番”为 8 倍
    assert verify_text("销量翻两番。", [{"growth_multiple": 4}]).ok is True
    assert verify_text("销量翻两番。", [{"growth_multiple": 3}]).ok is False
    assert verify_text("销量翻三番。", [{"growth_multiple": 8}]).ok is True
    assert verify_text("销量翻三番。", [{"growth_multiple": 4}]).ok is False


# ---------------------------------------------------------------- Wave 3B P2 全量反例回归


def test_p2_w3b_2_3_manifest_zero_egress_and_eligibility_config_dir(tmp_path: Path) -> None:
    """W3B-P2-2/3：租户纯本地锁下渠道清单零出网；资格校验严格透传自定义 config_dir。"""
    t = "t-p2-egress"
    lock_dir = tmp_path / "tenants" / t
    lock_dir.mkdir(parents=True, exist_ok=True)
    (lock_dir / "effective_config.lock.yaml").write_text(
        "schema_version: '2.0'\n"
        f"tenant_id: '{t}'\n"
        "lock_sha256: 'deadbeef'\n"
        "data_egress:\n"
        "  mode: pure_on_premise_template_only\n",
        encoding="utf-8",
    )

    called = False

    def _boom_transport(req: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("纯本地租户锁下绝不应发起渠道清单出网请求")

    import httpx

    client = httpx.Client(transport=httpx.MockTransport(_boom_transport))
    try:
        promo = cloud_advisor.load_advisor_channel_promo(
            manifest_url="https://example.com/advisor-channel-manifest.json",
            http_client=client,
            tenant_id=t,
            config_dir=tmp_path,
        )
    finally:
        client.close()
    assert called is False
    assert promo["verified"] is False

    cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=t,
        cloud_enabled=True,
        instance_id="inst-1",
        activated_at="2026-11-01T00:00:00Z",
        cloud_base_url="https://cloud.example.com",
        allowed_roles=("boss",),
    )
    ok_elig, code, _ = cloud_advisor.evaluate_cloud_advisor_eligibility(
        viewer=ViewerContext(t, "u-boss", "boss", False, auth_method="session"),
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg,
        mode="standard",
        daily_used=0,
        intent="overview",
        config_dir=tmp_path,
    )
    assert ok_elig is False
    assert code == "zero_egress"


def test_p2_w3b_4_5_6_verifier_boundary_multipliers_and_codes() -> None:
    """W3B-P2-4/5/6：原文抹空带数字边界；增长两番/增长一倍/visit_times 防误放；收窄 TOP/T+。"""
    # W3B-P2-4: note="1.5" 绝不能把 "11.5" 啃剩 "1" 进而命中 list_counts=1
    assert verify_text("净利 11.5 。", [{"items": [{"a": 1}], "note": "1.5"}]).ok is False
    # W3B-P2-5: 无“翻”字的“增长了两番”(=4x)、增长一倍不碰 0%/100% 比率、visit_times 不算倍数
    assert verify_text("销量增长了两番。", [{"change_pct": 100}]).ok is False
    assert verify_text("销量增长了两番。", [{"growth_multiple": 4}]).ok is True
    assert verify_text("销量增长一倍。", [{"return_rate": 0, "coverage_ratio": 1.0}]).ok is False
    assert verify_text("销量增长一倍。", [{"sales_change_pct": 100}]).ok is True
    assert verify_text("销量两倍。", [{"visit_times": 2}]).ok is False
    # W3B-P2-6: TOP99 与账期 T+45 / T+30 必拦，系统复盘标签 T+3 / TOP1 放行
    assert verify_text("TOP99门店贡献主要销量。", []).ok is False
    assert verify_text("建议账期压到T+45。", []).ok is False
    assert verify_text("建议账期压到T+30。", []).ok is False
    assert (
        verify_text(
            "按 L1 口径与 T+3 复盘节奏，毛利率最高商品 TOP1 净销售 200.00 元。",
            [{"net_sales_cents": 20000}],
        ).ok
        is True
    )


def test_p2_w3b_7_8_9_polish_ordinals_action_clauses_and_ephemeral_rules(
    tmp_path: Path,
) -> None:
    """W3B-P2-7/8/9：润色豁免序号与负号同义；行动建议动词不误杀；重启恢复完整权威禁令。"""
    import time

    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorKnowledgeItem

    # 1) W3B-P2-7: 列表序号 + "-5%" <-> "下降 5%" 合法润色放行，编造数字仍拦
    pctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="本月怎么样",
        polish_base_reply="本期净销 100.00 元，环比 -5.0%，毛利率 23.5%。",
        local_reply_suffix="",
        safe_tool_rows=[
            {"net_sales_cents": 10000, "change_pct": -5.0, "gross_margin_rate": 0.235}
        ],
        pure_on_premise=False,
    )
    assert (
        ai_advisor._verify_advisor_polish(
            "1. 本期净销 100.00 元；2. 环比下降 5.0%；3. 毛利率 23.5%。", pctx
        )
        is True
    )
    assert (
        ai_advisor._verify_advisor_polish(
            "1. 本期净销 100.00 元；2. 环比下降 5.0%；3. 毛利率 23.5%，另增 88 元。", pctx
        )
        is False
    )

    # 2) W3B-P2-8: 云端 action_plan 执行动词不误杀，但虚假“本期销售大幅提升”仍拦
    base_draft = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板",
        reply="本期净销下降。",
        metrics=[],
        bullets=["本期净销下降。"],
        disclosure="本机直查",
    )
    long_rule = (
        "公司红线前置说明：" + ("须严格核查门店账期与回款节奏，" * 20) + "禁止延长赊销账期。"
    )
    assert len(long_rule) > 300
    auth_rule = AdvisorKnowledgeItem(
        kind="company_rule",
        title="赊销红线（应收）",
        summary=long_rule,
        authority_label="安全底线 · v1",
        source_ref="judgment_rule:R-LONG",
        conflict_flag=False,
    )
    object.__setattr__(base_draft, "_authoritative_company_rules", (auth_rule,))
    assert "_authoritative_company_rules" not in base_draft.model_dump(mode="json")

    # 3) W3B-P2-9: ephemeral 上下文跨进程持久化并恢复完整未截断 _authoritative_company_rules
    xpriv = X25519PrivateKey.generate()
    job_hash = "a" * 64
    ctx_in = cloud_advisor._LocalJobContext(
        tenant_id="t-p2-ephem",
        owner_user_id="u-boss",
        job_token_hash=job_hash,
        cloud_job_id="cj-1",
        mode="standard",
        x25519_priv=xpriv,
        packet={"signal_facts": [{"slot": "F1", "direction": "down"}]},
        local_fact_map={"F1": "净销下降 10%"},
        local_entity_map={},
        local_draft=base_draft,
        viewer_role="boss",
        expires_at_epoch=time.time() + 3600,
    )
    cloud_advisor._save_ephemeral_x25519_key("t-p2-ephem", job_hash, xpriv, config_dir=tmp_path)
    cloud_advisor._save_ephemeral_job_context(ctx_in, config_dir=tmp_path)
    restored = cloud_advisor._load_ephemeral_job_context(
        "t-p2-ephem", "u-boss", job_hash, config_dir=tmp_path
    )
    assert restored is not None
    restored_rules = getattr(restored.local_draft, "_authoritative_company_rules", None)
    assert restored_rules is not None
    assert len(restored_rules) == 1
    assert "禁止延长赊销账期" in restored_rules[0].summary

    # 4) W3B-P2-8 实跑：BYOK 行动建议“建议增加拜访/铺货”放行，而虚假“本期销售大幅提升”必回退
    import json

    import httpx

    byok_cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id="t-p2-byok",
        allowed_roles=("boss",),
        byok_enabled=True,
        byok_provider="openai",
        byok_base_url="https://api.openai.com/v1",
        byok_model="gpt-4o-mini",
    )
    cloud_advisor.write_tenant_byok_secret("t-p2-byok", api_key="sk-test-byok", config_dir=tmp_path)
    ok_payload = json.dumps(
        {
            "headline": "{{F1}}，需及时跟进重点门店。",
            "bullets": ["建议增加拜访频次，优先排查断货。", "{{F1}}下降，建议增加铺货与陈列。"],
        },
        ensure_ascii=False,
    )
    bad_payload = json.dumps(
        {
            "headline": "本期销售大幅提升，经营表现亮眼。",
            "bullets": ["继续保持现有节奏。"],
        },
        ensure_ascii=False,
    )
    for body_txt, expect_mode in ((ok_payload, "byok_verified"), (bad_payload, "deterministic")):
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda _req, bt=body_txt: httpx.Response(
                    200, json={"choices": [{"message": {"content": bt}}]}
                )
            )
        )
        try:
            out_rep = cloud_advisor.run_byok_advisor_reply(
                viewer=ViewerContext("t-p2-byok", "u-boss", "boss", False, auth_method="session"),
                authenticated_role="boss",
                lens_switched=False,
                cfg=byok_cfg,
                local_draft=_draft(),
                intent="overview",
                config_dir=tmp_path,
                http_client=client,
                resolver=lambda _h: [ip_address("93.184.216.34")],
            )
        finally:
            client.close()
        assert out_rep.engine_mode == expect_mode


def test_p2_w3b_10_11_byok_kdf_external_file_and_v1_downgrade_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3B-P2-10/11：PBKDF2 派生、外置主密钥文件、原子生成主密钥、禁止 v1 明文回退注入。"""
    import hashlib
    import json
    import os

    # 1) 非 32 字节口令走 PBKDF2（不再裸 sha256），且外置主密钥文件生效
    raw_sha = hashlib.sha256(b"my-passphrase").digest()
    kdf_key = cloud_advisor._derive_byok_master_key("my-passphrase")
    assert len(kdf_key) == 32
    assert kdf_key != raw_sha

    ext_key_file = tmp_path / "external.master.key"
    ext_key_file.write_bytes(os.urandom(32))
    if os.name != "nt":
        os.chmod(ext_key_file, 0o600)
    monkeypatch.delenv("SMB_BYOK_MASTER_KEY", raising=False)
    monkeypatch.setenv("SMB_BYOK_MASTER_KEY_FILE", str(ext_key_file))
    inst_dir = tmp_path / "inst"
    cloud_advisor.write_tenant_byok_secret("t-ext", api_key="sk-ext-1234", config_dir=inst_dir)
    assert cloud_advisor.read_tenant_byok_secret("t-ext", config_dir=inst_dir) == "sk-ext-1234"
    assert not (inst_dir / "byok" / ".master.key").exists()

    # 2) 切回本机原子 .master.key；写入 v2 后再替换注入 v1 明文文件必须拦截
    monkeypatch.delenv("SMB_BYOK_MASTER_KEY_FILE", raising=False)
    inst_dir2 = tmp_path / "inst2"
    cloud_advisor.write_tenant_byok_secret("t-seal", api_key="sk-real-9999", config_dir=inst_dir2)
    mk = inst_dir2 / "byok" / ".master.key"
    assert mk.is_file()
    assert mk.stat().st_size == 32
    assert not list((inst_dir2 / "byok").glob("*.tmp"))

    secret_path = cloud_advisor._byok_secret_path("t-seal", inst_dir2)
    secret_path.write_text(
        json.dumps({"tenant_id": "t-seal", "api_key": "sk-attacker-v1"}), encoding="utf-8"
    )
    if os.name != "nt":
        os.chmod(secret_path, 0o600)
    with pytest.raises(cloud_advisor.CloudAdvisorError) as ei:
        cloud_advisor.read_tenant_byok_secret("t-seal", config_dir=inst_dir2)
    assert ei.value.code == "byok_plaintext_downgrade_blocked"


def test_p2_w3b_12_13_14_bridge_asof_partial_reversal_and_outlet_local_truth(
    seed, as_role
) -> None:
    """W3B-P2-12/13/14：桥接按 as_of 截断与部分红冲净额；售点回包强制校验本地上送枚举真值。"""
    from shangmao.remote_brain.anonymizer import (
        SessionAnonMap,
        verify_and_render_outlet_response,
    )
    from shangmao.remote_brain.bridge import (
        build_anonymized_outlet_scoring_payload,
        invoke_bleed_stop_diagnosis,
    )

    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, :cut, 'synth', 'p2-w3b-bridge') RETURNING batch_id"
                ),
                {"t": t, "cut": datetime(2026, 1, 10, 18, tzinfo=UTC)},
            ).scalar_one()
        )
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-BR1', '桥接测试店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        pid = int(
            s.execute(
                text(
                    "INSERT INTO std_products ("
                    " tenant_id, sku, name, base_category, unit_cost_cents"
                    ") VALUES (:t, 'SKU-BR1', '桥接测试品', '饮品', 600) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        wh_sell = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主可售仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        wh_ret = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '退货不可售仓', 'damaged', FALSE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # W3B-P2-12a: 1 月 8 日可售仓有临期品；1 月 10 日仅不可售仓有更新快照 -> 仍应识别临期品
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots ("
                " tenant_id, snapshot_date, warehouse_id, product_id,"
                " on_hand, allocated, available, expiry_date"
                ") VALUES"
                " (:t, DATE '2026-01-08', :ws, :p, 10, 0, 10, DATE '2026-01-25'),"
                " (:t, DATE '2026-01-10', :wr, :p, 5, 0, 5, NULL)"
            ),
            {"t": t, "ws": wh_sell, "wr": wh_ret, "p": pid},
        )
        # W3B-P2-12b: 1 月 20 日晚于 as_of=1 月 10 日创建的费用记录不得进入 promo 计数
        s.execute(
            text(
                "INSERT INTO fin_fee_ledger ("
                " tenant_id, period, counterparty, item_name, receivable_cents, received_cents,"
                " due_date, evidence_status, created_at"
                ") VALUES (:t, '2026-01', '某厂', '未来新建费用', 1000, 0,"
                " DATE '2026-01-25', 'pending', TIMESTAMPTZ '2026-01-20T10:00:00+00:00')"
            ),
            {"t": t},
        )
        # W3B-P2-13: 原单 10@1000（部分红冲 3@1000 -> 净留 7@1000，绝不整单归零）
        o1 = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders ("
                    " tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    " delivery_store_id, order_status, is_reversal, batch_id"
                    ") VALUES (:t, 'SO-BR-1', DATE '2026-01-05', '2026-01-05 09:00', :c, :c,"
                    " 'confirmed', FALSE, :b) RETURNING order_id"
                ),
                {"t": t, "c": cid, "b": bid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines ("
                " tenant_id, order_id, product_id, trade_unit, trade_qty,"
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents"
                ") VALUES (:t, :o, :p, '件', 10, 1000, '件', 10, 600)"
            ),
            {"t": t, "o": o1, "p": pid},
        )
        o1_rev = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders ("
                    " tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    " delivery_store_id, order_status, is_reversal, original_doc_id, batch_id"
                    ") VALUES (:t, 'SO-BR-1-REV', DATE '2026-01-06', '2026-01-06 09:00', :c, :c,"
                    " 'confirmed', TRUE, :orig, :b) RETURNING order_id"
                ),
                {"t": t, "c": cid, "orig": o1, "b": bid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines ("
                " tenant_id, order_id, product_id, trade_unit, trade_qty,"
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents"
                ") VALUES (:t, :o, :p, '件', 3, 1000, '件', 3, 600)"
            ),
            {"t": t, "o": o1_rev, "p": pid},
        )

    captured_ctx: dict[str, Any] = {}

    class _CaptureClient:
        def diagnose_expert(self, req_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            captured_ctx.update(req_payload.get("entity_context") or {})
            return {
                "diagnosis_label_key": "diag_label_bleed_margin_drift",
                "summary_template_key": "diag_summary_bleed_margin_drift",
                "summary_slots": {
                    "margin_band": captured_ctx["margin_band"],
                    "margin_trend_band": captured_ctx["margin_trend_band"],
                },
                "matched_counter_examples": [],
                "boss_options": [],
                "followup_template_key": "followup_check_safety_floor_7d",
            }

    with as_role(t, "boss-1", "boss") as s:
        invoke_bleed_stop_diagnosis(
            s, t, caller_role="boss", as_of=date(2026, 1, 10),
            client_override=_CaptureClient(),  # type: ignore[arg-type]
        )
        assert captured_ctx["expiry_risk_sku_count"] == 1
        assert captured_ctx["unclaimed_promo_expiring_count"] == 0
        # 净销 7000 成本 4200 -> 40% 毛利率（若整单归零则会变成 unknown）
        assert captured_ctx["margin_band"] != "unknown"

        outlet_payload, _, _, _ = build_anonymized_outlet_scoring_payload(
            s, t, date(2026, 1, 10)
        )
        assert len(outlet_payload["store_sku_facts"]) == 1
        assert outlet_payload["store_sku_facts"][0]["net_purchase_days_60d"] == 1

    # W3B-P2-14: 售点回包强制校验本地上送真值，云端同篡改 C1->C3 必拦
    amap = SessionAnonMap()
    ast = amap.register_store(101, "甲店")
    ap = amap.register_prospect("P-1", "空白店A")
    local_pl = {
        "grids": [{"anon_grid_id": "G1", "trade_area_code": "C1"}],
        "stores": [{"anon_store_id": ast, "anon_grid_id": "G1", "format_code": "convenience"}],
        "prospects": [
            {
                "anon_prospect_id": ap,
                "anon_grid_id": "G1",
                "format_code": "convenience",
                "nearest_distance_band": "le_300m",
            }
        ],
        "products": [],
    }
    forged_resp = {
        "engine_version": "cloud",
        "as_of_date": "2026-01-10",
        "gap_sell_items": [],
        "high_potential_existing_stores": [],
        "high_potential_prospects": [
            {
                "anon_prospect_id": ap,
                "rank_in_format": 1,
                "tier": "high_potential",
                "evidence_facts": {
                    "trade_area_code": "C3",
                    "nearby_peer_count": 1,
                    "valid_factor_count": 3,
                },
                "reason_template_key": "prospect_high_pot_with_peers",
                "reason_slots": {
                    "trade_area_code": "C3",
                    "nearby_peer_count": 1,
                    "valid_factor_count": 3,
                },
            }
        ],
    }
    with pytest.raises(RemoteBrainResponseError, match="本地真值不一致"):
        verify_and_render_outlet_response(
            forged_resp,
            anon_map=amap,
            uploaded_store_count=1,
            out_of_stock_anon_skus=frozenset(),
            local_payload=local_pl,
        )
