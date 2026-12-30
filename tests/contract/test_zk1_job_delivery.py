"""ZK1-12 / ZK1-16 云端异步任务独立交付、刷新恢复、幂等取回与越权隔离契约测试（T13, T20）。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import text

from shangmao.api import cloud_advisor
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric, AdvisorScope
from shangmao.db.session import rls_session
from tests.zk1_fixtures import seed_s1_two_stores_two_months

pytestmark = pytest.mark.contract


def _encrypt_v2_envelope(
    *,
    client_pub_b64: str,
    cloud_job_id: str,
    principal_id: str,
    tier: str,
    settled_credits: int,
    reply_obj: dict[str, Any],
) -> dict[str, Any]:
    c_pub = X25519PublicKey.from_public_bytes(base64.b64decode(client_pub_b64))
    s_priv = X25519PrivateKey.generate()
    shared = s_priv.exchange(c_pub)
    aead_key = HKDF(
        algorithm=SHA256(),
        length=32,
        salt=None,
        info=cloud_advisor.HKDF_INFO,
    ).derive(shared)
    nonce = os.urandom(12)
    aad = f"zhuoke-v2:{cloud_job_id}:{principal_id}:{tier}:{settled_credits}".encode()
    payload = {
        "actual_tier": tier,
        "settled_credits": settled_credits,
        "trigger_source": "auto_standard" if tier == "standard" else "user_confirmed",
        "reply": reply_obj,
    }
    ct = AESGCM(aead_key).encrypt(
        nonce, json.dumps(payload, ensure_ascii=False).encode("utf-8"), aad
    )
    return {
        "aad_version": "v2",
        "ephemeral_server_pubkey_b64": base64.b64encode(
            s_priv.public_key().public_bytes_raw()
        ).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }


def _make_scoped_draft(
    *,
    role: str,
    reply_text: str,
    store_key: str | None = None,
) -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent="attribution",
        intent_label="波动归因",
        engine_mode="deterministic",
        role=role,
        role_label=role,
        reply=reply_text,
        metrics=[AdvisorMetric(label="本期净销售额", value="¥300.00", sub="较上期 +50.0%")],
        bullets=["松林超市 9 月净销 ¥300.00"],
        disclosure="本机账本直查",
        query_scope=AdvisorScope(
            period_start=date(2026, 9, 1),
            period_end=date(2026, 10, 1),
            as_of_date=date(2026, 9, 30),
            store_key=store_key,
        ),
    )


def test_zk1_12_t13_t20_out_of_order_refresh_recovery_idempotency_rls_and_zero_egress(
    seed, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T13/T20：双任务逆序完成、刷新恢复短时句柄、缺密钥诚实提示、幂等取回与越权/零出网阻断。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"{seed.tenant_id}_zk1_12"
    with seed.session() as db, db.begin():
        s1 = seed_s1_two_stores_two_months(db, tid)
        ck_rows = (
            db.execute(
                text(
                    "SELECT customer_id, canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t"
                ),
                {"t": tid},
            )
            .mappings()
            .all()
        )
        ck_by_id = {int(r["customer_id"]): str(r["canonical_key"]) for r in ck_rows}
        sl_ck = ck_by_id[int(s1["songlin_id"])]
        sa_ck = ck_by_id[int(s1["shuian_id"])]
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid, tmp_path))

    boss = ViewerContext(
        tenant_id=tid, user_id="u_boss_12", role="boss", auth_method="session", is_demo=False
    )
    ops = ViewerContext(
        tenant_id=tid, user_id="u_ops_12", role="ops", auth_method="session", is_demo=False
    )
    other_tenant_boss = ViewerContext(
        tenant_id="t_zk1_12_other",
        user_id="u_boss_12",
        role="boss",
        auth_method="session",
        is_demo=False,
    )
    cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=tid,
        cloud_enabled=True,
        cloud_base_url="https://cloud.example.invalid",
        instance_id="inst_zk1_12",
        principal_id="pri_zk1_12",
        allowed_roles=("boss", "admin", "finance", "ops"),
        per_user_daily_credit_cap=500,
    )

    submit_calls: list[str] = []
    poll_calls: list[str] = []

    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        draft1 = _make_scoped_draft(role="boss", reply_text="任务一本机草稿", store_key=sl_ck)
        draft2 = _make_scoped_draft(role="boss", reply_text="任务二本机草稿", store_key=sa_ck)

        def _submit_handler(req: httpx.Request) -> httpx.Response:
            jid = f"cj_12_{len(submit_calls) + 1}"
            submit_calls.append(jid)
            return httpx.Response(202, json={"job_id": jid, "status": "running"})

        sub_cli = httpx.Client(transport=httpx.MockTransport(_submit_handler))
        sub1 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=boss,
            cfg=cfg,
            local_draft=draft1,
            mode="standard",
            config_dir=tmp_path,
            http_client=sub_cli,
        )
        sub2 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=boss,
            cfg=cfg,
            local_draft=draft2,
            mode="expert",
            config_dir=tmp_path,
            http_client=sub_cli,
        )
        assert len(submit_calls) == 2

    tok1 = sub1["job_token"]
    tok2 = sub2["job_token"]
    h1 = hashlib.sha256(tok1.encode("utf-8")).hexdigest()
    h2 = hashlib.sha256(tok2.encode("utf-8")).hexdigest()
    ctx1 = cloud_advisor._JOB_CACHE.get(tid, boss.user_id, h1)
    ctx2 = cloud_advisor._JOB_CACHE.get(tid, boss.user_id, h2)
    assert ctx1 is not None
    assert ctx2 is not None

    # 模拟页面刷新：前端丢失原始 tok1 / tok2，且后端进程内存缓存清空，仅保留数据库 + 0600 临时上下文
    cloud_advisor._JOB_CACHE.remove(tid, boss.user_id, h1)
    cloud_advisor._JOB_CACHE.remove(tid, boss.user_id, h2)

    # 1) 跨用户（ops）与跨租户不得看到或取回 boss 的任务
    with rls_session(tid, ops.user_id, "ops", engine=app_engine) as s_ops:
        ops_recent = cloud_advisor.list_recoverable_cloud_advisor_jobs(
            s_ops, viewer=ops, cfg=cfg, config_dir=tmp_path
        )
        assert ops_recent["items"] == []
        with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_ops:
            cloud_advisor.poll_cloud_advisor_job(
                s_ops, viewer=ops, cfg=cfg, job_token=tok1, config_dir=tmp_path
            )
        assert exc_ops.value.status_code == 404

    with rls_session(
        other_tenant_boss.tenant_id, other_tenant_boss.user_id, "boss", engine=app_engine
    ) as s_other:
        other_recent = cloud_advisor.list_recoverable_cloud_advisor_jobs(
            s_other, viewer=other_tenant_boss, cfg=cfg, config_dir=tmp_path
        )
        assert other_recent["items"] == []

    # 2) 本人刷新恢复：拿到短时签名恢复句柄（绝不含原始 job_token 或私钥）
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        recent = cloud_advisor.list_recoverable_cloud_advisor_jobs(
            s, viewer=boss, cfg=cfg, config_dir=tmp_path
        )
        items_by_id = {it["cloud_job_id"]: it for it in recent["items"]}
        assert "cj_12_1" in items_by_id
        assert "cj_12_2" in items_by_id
        rec_tok_1 = items_by_id["cj_12_1"]["recovery_token"]
        rec_tok_2 = items_by_id["cj_12_2"]["recovery_token"]
        assert rec_tok_1.startswith("zkrec.")
        assert tok1 not in rec_tok_1
        assert rec_tok_2.startswith("zkrec.")
        assert tok2 not in rec_tok_2
        assert items_by_id["cj_12_1"]["local_draft"]["reply"] == "任务一本机草稿"

        # 3) 跨用户盗用 boss 的恢复句柄必须被拒绝
    with rls_session(tid, ops.user_id, "ops", engine=app_engine) as s_ops:
        with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_steal:
            cloud_advisor.poll_cloud_advisor_job(
                s_ops, viewer=ops, cfg=cfg, job_token=rec_tok_1, config_dir=tmp_path
            )
        assert exc_steal.value.status_code in (403, 404)

    # 4) 同用户若角色降级/变更（boss -> finance），不得跨角色恢复或取回原 boss 任务
    boss_as_fin = ViewerContext(
        tenant_id=tid, user_id=boss.user_id, role="finance", auth_method="session", is_demo=False
    )
    with rls_session(tid, boss.user_id, "finance", engine=app_engine) as s_fin:
        fin_recent = cloud_advisor.list_recoverable_cloud_advisor_jobs(
            s_fin, viewer=boss_as_fin, cfg=cfg, config_dir=tmp_path
        )
        assert fin_recent["items"] == []
        with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_role:
            cloud_advisor.poll_cloud_advisor_job(
                s_fin, viewer=boss_as_fin, cfg=cfg, job_token=tok1, config_dir=tmp_path
            )
        assert exc_role.value.status_code in (403, 404)

    # 5) 逆序完成：任务二（cj_12_2）先通过恢复句柄完成，任务一（cj_12_1）仍 running 随后再完成
    env2 = _encrypt_v2_envelope(
        client_pub_b64=ctx2.packet["client_x25519_pubkey_b64"],
        cloud_job_id="cj_12_2",
        principal_id="pri_zk1_12",
        tier="expert",
        settled_credits=50,
        reply_obj={
            "headline": "专家团研判结论：建议优先跟进终端陈列",
            "diagnosis_claims": [],
            "root_causes": ["核心终端动销需持续跟进陈列"],
            "action_plan": [],
            "risk_warnings": [],
            "citations": [],
            "followups": [],
        },
    )
    env1 = _encrypt_v2_envelope(
        client_pub_b64=ctx1.packet["client_x25519_pubkey_b64"],
        cloud_job_id="cj_12_1",
        principal_id="pri_zk1_12",
        tier="standard",
        settled_credits=20,
        reply_obj={
            "headline": "资深专家研判结论：建议持续跟进终端补货",
            "diagnosis_claims": [],
            "root_causes": ["重点终端拿货节奏需持续核实"],
            "action_plan": [],
            "risk_warnings": [],
            "citations": [],
            "followups": [],
        },
    )
    job1_done = False

    def _poll_handler(req: httpx.Request) -> httpx.Response:
        poll_calls.append(str(req.url.path))
        if req.url.path.endswith("/ack"):
            return httpx.Response(200, json={"acked": True})
        if req.url.path.endswith("/cj_12_2"):
            return httpx.Response(
                200,
                json={
                    "status": "ready",
                    "actual_tier": "expert",
                    "credits_charged": 50,
                    "balance_credits": 250,
                    "envelope": env2,
                },
            )
        if req.url.path.endswith("/cj_12_1"):
            if not job1_done:
                return httpx.Response(200, json={"status": "running", "poll_after_ms": 1200})
            return httpx.Response(
                200,
                json={
                    "status": "ready",
                    "actual_tier": "standard",
                    "credits_charged": 20,
                    "balance_credits": 230,
                    "envelope": env1,
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    poll_cli = httpx.Client(transport=httpx.MockTransport(_poll_handler))

    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        p1_running = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss, cfg=cfg, job_token=rec_tok_1, config_dir=tmp_path, http_client=poll_cli
        )
        p2_ready = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss, cfg=cfg, job_token=rec_tok_2, config_dir=tmp_path, http_client=poll_cli
        )
        assert p1_running["status"] == "running"
        assert p2_ready["status"] == "ready"
        assert "专家团研判结论" in p2_ready["response"]["reply"]

        job1_done = True
        p1_ready = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss, cfg=cfg, job_token=rec_tok_1, config_dir=tmp_path, http_client=poll_cli
        )
        assert p1_ready["status"] == "ready"
        assert "资深专家研判结论" in p1_ready["response"]["reply"]

        # 6) 重复取回已完成结果：幂等返回落库明文，不再访问远端且不重复计费
        before_polls = len(poll_calls)
        before_Submit = len(submit_calls)
        used_before = cloud_advisor.get_user_daily_credits_used(s, tid, boss.user_id)
        p2_again = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss, cfg=cfg, job_token=rec_tok_2, config_dir=tmp_path, http_client=poll_cli
        )
        assert p2_again["status"] == "ready"
        assert "专家团研判结论" in p2_again["response"]["reply"]
        assert len(poll_calls) == before_polls
        assert len(submit_calls) == before_Submit
        assert cloud_advisor.get_user_daily_credits_used(s, tid, boss.user_id) == used_before

    # 7) 门店内可见性变更（例如门店从账本可见范围移除或管理员收窄 allowed_roles）：拒绝取回旧任务
    cfg_no_boss = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=tid,
        cloud_enabled=True,
        cloud_base_url="https://cloud.example.invalid",
        instance_id="inst_zk1_12",
        principal_id="pri_zk1_12",
        allowed_roles=("admin",),
        per_user_daily_credit_cap=500,
    )
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_vis:
            cloud_advisor.poll_cloud_advisor_job(
                s, viewer=boss, cfg=cfg_no_boss, job_token=rec_tok_1, config_dir=tmp_path
            )
        assert exc_vis.value.status_code == 403
    # 同时验证当任务引用了一个当前不可见的 store_key 时同样 403 拒绝取回
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        sub_ghost = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=boss,
            cfg=cfg,
            local_draft=_make_scoped_draft(
                role="boss", reply_text="不可见店草稿", store_key="cust:ghost:NOT-VISIBLE"
            ),
            mode="standard",
            config_dir=tmp_path,
            http_client=sub_cli,
        )
        with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_ghost:
            cloud_advisor.poll_cloud_advisor_job(
                s, viewer=boss, cfg=cfg, job_token=sub_ghost["job_token"], config_dir=tmp_path
            )
        assert exc_ghost.value.status_code == 403

    # 8) 临时密钥/上下文丢失时的诚实披露 + 开启全局零出网锁后绝不发生远端轮询
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        sub3 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=boss,
            cfg=cfg,
            local_draft=_make_scoped_draft(role="boss", reply_text="任务三草稿"),
            mode="standard",
            config_dir=tmp_path,
            http_client=sub_cli,
        )
        tok3 = sub3["job_token"]
        h3 = hashlib.sha256(tok3.encode("utf-8")).hexdigest()
        cloud_advisor._erase_ephemeral_x25519_key(tid, h3, config_dir=tmp_path)
        cloud_advisor._JOB_CACHE.remove(tid, boss.user_id, h3)

        recent_lost = cloud_advisor.list_recoverable_cloud_advisor_jobs(
            s, viewer=boss, cfg=cfg, config_dir=tmp_path
        )
        lost_item = next(
            it for it in recent_lost["items"] if it["cloud_job_id"] == submit_calls[-1]
        )
        assert lost_item["context_missing"] is True
        assert "费用" in lost_item["message"]

        lost_poll = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss, cfg=cfg, job_token=tok3, config_dir=tmp_path, http_client=poll_cli
        )
        assert lost_poll["status"] == "expired"
        assert "费用" in lost_poll["message"]

        # 开启零出网锁后禁止轮询远端
        monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
        before_ze_polls = len(poll_calls)
        with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_ze:
            cloud_advisor.poll_cloud_advisor_job(
                s,
                viewer=boss,
                cfg=cfg,
                job_token=rec_tok_2,
                config_dir=tmp_path,
                http_client=poll_cli,
            )
        assert exc_ze.value.code == "zero_egress_blocked"
        assert len(poll_calls) == before_ze_polls



def test_zk1_16_t07_t08_t13_midflight_rule_restore_ready_refetch_and_settled_fallback(
    app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T07/T08/T13：等待期新规 + 清空进程内存恢复 + 已完成任务重取 + 已结算回退重取不虚报退费。"""
    import uuid
    from datetime import date

    from shangmao.api.cockpit_schemas import AdvisorAction, AdvisorMetric, AdvisorSignal
    from shangmao.knowledge.judgment_kb import upsert_judgment_rule

    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_zk1_16_job_{uuid.uuid4().hex[:6]}"
    boss = ViewerContext(
        tenant_id=tid,
        user_id="u_boss_16",
        role="boss",
        display_name="老板16",
        auth_method="session",
        is_demo=False,
    )
    cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=tid,
        cloud_enabled=True,
        cloud_base_url="https://cloud.example.invalid",
        instance_id="inst_zk1_16",
        principal_id="pri_zk1_16",
        allowed_roles=("boss", "admin"),
        per_user_daily_credit_cap=500,
    )
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid, tmp_path))

    submit_count = 0

    def _sub_handler(req: httpx.Request) -> httpx.Response:
        nonlocal submit_count
        submit_count += 1
        return httpx.Response(202, json={"job_id": f"cj_16_{submit_count}", "status": "running"})

    sub_cli = httpx.Client(transport=httpx.MockTransport(_sub_handler))

    draft16 = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply="本期净销售额 ¥800.00，环比下降 20.0%。",
        disclosure="本机台账确定性核算",
        metrics=[
            AdvisorMetric(
                label="本期净销售",
                value="¥800.00",
                sub="环比 -20.0%",
                signal=AdvisorSignal(
                    code="revenue_mom",
                    denominator="baseline_net_sales",
                    delta=-20.0,
                ),
            )
        ],
        bullets=["请先核对重点门店订单明细。"],
    )

    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        for idx in (1, 2):
            upsert_judgment_rule(
                s,
                tenant_id=tid,
                actor_user_id=boss.user_id,
                actor_role="boss",
                rule_code=f"ZK16-PRE-{idx}",
                domain="strategic_posture",
                title=f"常规规则 {idx}",
                rule_statement="坚持先核对门店库存与动销。",
                visibility_tier="public",
                target_intents=["overview"],
                valid_from=date(2026, 1, 1),
            )
        # 1) 提交两个任务（此时尚无第 3 条禁赊销延期规则）：job1 稍后返回违规动作，job2 返回合规动作
        sub1 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=boss,
            cfg=cfg,
            local_draft=draft16,
            mode="expert",
            config_dir=tmp_path,
            http_client=sub_cli,
        )
        sub2 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=boss,
            cfg=cfg,
            local_draft=draft16,
            mode="expert",
            config_dir=tmp_path,
            http_client=sub_cli,
        )
        assert submit_count == 2

        tok1 = sub1["job_token"]
        tok2 = sub2["job_token"]
        h1 = hashlib.sha256(tok1.encode("utf-8")).hexdigest()
        h2 = hashlib.sha256(tok2.encode("utf-8")).hexdigest()
        ctx1_orig = cloud_advisor._JOB_CACHE.get(tid, boss.user_id, h1)
        ctx2_orig = cloud_advisor._JOB_CACHE.get(tid, boss.user_id, h2)
        assert ctx1_orig is not None
        assert ctx2_orig is not None
        pub1 = ctx1_orig.packet["client_x25519_pubkey_b64"]
        pub2 = ctx2_orig.packet["client_x25519_pubkey_b64"]

        # 2) 等待交付期间，老板新增第 3 条 >320 字红线规则（禁延长赊销账期 / 禁低于成本放货）
        long_p = "渠道信用管理必须坚持逐笔审批与风控留痕，严防坏账累积冲击现金流。" * 12
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id=boss.user_id,
            actor_role="boss",
            rule_code="ZK16-MIDFLIGHT-3",
            domain="boss_redline",
            title="等待期间新生效账期红线",
            rule_statement=f"{long_p}严禁延长客户赊销账期，严禁低于成本价销售。",
            visibility_tier="fin_cost",
            target_intents=["overview"],
            valid_from=date(2026, 1, 1),
        )

    # 3) 清空进程内 _JOB_CACHE，强制从 0600 临时隔离上下文恢复！
    cloud_advisor._JOB_CACHE.clear()

    env_violating = _encrypt_v2_envelope(
        client_pub_b64=pub1,
        cloud_job_id="cj_16_1",
        principal_id="pri_zk1_16",
        tier="expert",
        settled_credits=50,
        reply_obj={
            "headline": "需要稳住重点门店拿货",
            "diagnosis_claims": [
                {
                    "fact_slot": "F1",
                    "stated_direction": "down",
                    "statement": "净销售环比下降 {{F1}}。",
                }
            ],
            "root_causes": [],
            "action_plan": [
                {
                    "priority": "high",
                    "action": "先把赊销账期再延长以缓解门店资金压力",
                    "expected_effect": "维持拿货",
                }
            ],
            "risk_warnings": [],
            "followups": [
                {"label": "先把赊销账期再延长方案", "followup_focus": "action_steps"}
            ],
        },
    )

    env_compliant = _encrypt_v2_envelope(
        client_pub_b64=pub2,
        cloud_job_id="cj_16_2",
        principal_id="pri_zk1_16",
        tier="expert",
        settled_credits=50,
        reply_obj={
            "headline": "重点门店需先盘点库存",
            "diagnosis_claims": [
                {
                    "fact_slot": "F1",
                    "stated_direction": "down",
                    "statement": "净销售环比下降 {{F1}}。",
                }
            ],
            "root_causes": [],
            "action_plan": [
                {
                    "priority": "high",
                    "action": "优先回访重点门店核查库存",
                    "expected_effect": "稳住复购",
                }
            ],
            "risk_warnings": [],
            "followups": [],
        },
    )

    def _poll_16(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path.endswith("/ack"):
            return httpx.Response(200, json={"ok": True})
        if req.url.path.endswith("/cj_16_1"):
            return httpx.Response(
                200,
                json={
                    "status": "ready",
                    "actual_tier": "expert",
                    "credits_charged": 50,
                    "balance_credits": 900,
                    "envelope": env_violating,
                },
            )
        return httpx.Response(
            200,
            json={
                "status": "ready",
                "actual_tier": "expert",
                "credits_charged": 50,
                "balance_credits": 850,
                "envelope": env_compliant,
            },
        )

    poll_cli_16 = httpx.Client(transport=httpx.MockTransport(_poll_16))

    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        # 3a) 等待期新规生效：恢复的 job1 被拦截降为 deterministic，已结算 50 分不虚报退费！
        r1 = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss, cfg=cfg, job_token=tok1, config_dir=tmp_path, http_client=poll_cli_16
        )
        assert r1["status"] == "ready"
        assert r1["credits_charged"] == 50
        assert r1["response"]["engine_mode"] == "deterministic"
        assert r1["response"]["cloud_credits_charged"] == 50
        assert "赊销账期再延长" not in json.dumps(
            r1["response"], ensure_ascii=False, default=str
        )
        assert "未产生费用" not in r1["response"]["disclosure"]
        assert "已退费" not in r1["response"]["disclosure"]
        assert "已按账户明细结算" in r1["response"]["disclosure"]

        # 3b) 正常对照：同样从临时上下文恢复的合规 job2 正常通过（cloud_expert_verified）
        r2 = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss, cfg=cfg, job_token=tok2, config_dir=tmp_path, http_client=poll_cli_16
        )
        assert r2["status"] == "ready"
        assert r2["response"]["engine_mode"] == "cloud_expert_verified"
        assert r2["credits_charged"] == 50

    # 4) 再次清空内存，对“核验失败已结算任务（job1）”与“已完成任务事后新增禁令”重取
    cloud_advisor._JOB_CACHE.clear()
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        r1_refetch = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss, cfg=cfg, job_token=tok1, config_dir=tmp_path
        )
        assert r1_refetch["status"] == "ready"
        assert r1_refetch["credits_charged"] == 50
        assert r1_refetch["response"]["engine_mode"] == "deterministic"
        assert "未产生费用" not in r1_refetch["response"]["disclosure"]
        assert submit_count == 2

        # 模拟历史已完成落库响应含动作目标违规按钮，重取与恢复列表均须剔除按钮并剥离已核标记！
        stale_ready = AdvisorChatResponse.model_validate(r2["response"]).model_copy(
            update={
                "actions": [
                    AdvisorAction(
                        label="立即执行建议",
                        kind="link",
                        target="/v2?tab=advisor&prompt=请先低于单位成本放货",
                    )
                ]
            }
        )
        s.execute(
            text(
                "UPDATE sys_cloud_advisor_jobs "
                "SET acked_at = NULL, result_payload_json = CAST(:rp AS jsonb) "
                "WHERE job_token_hash = :h AND tenant_id = :tid"
            ),
            {
                "rp": json.dumps(stale_ready.model_dump(mode="json"), ensure_ascii=False),
                "h": h2,
                "tid": tid,
            },
        )
        r2_refetch = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss, cfg=cfg, job_token=tok2, config_dir=tmp_path
        )
        assert r2_refetch["response"]["engine_mode"] == "deterministic"
        assert r2_refetch["credits_charged"] == 50
        assert "低于单位成本放货" not in json.dumps(
            r2_refetch["response"], ensure_ascii=False, default=str
        )
        assert "未产生费用" not in r2_refetch["response"]["disclosure"]

        rec_list = cloud_advisor.list_recoverable_cloud_advisor_jobs(
            s, viewer=boss, cfg=cfg, config_dir=tmp_path
        )
        rec_j2 = next(it for it in rec_list["items"] if it["cloud_job_id"] == "cj_16_2")
        assert rec_j2["response"]["engine_mode"] == "deterministic"
        assert "低于单位成本放货" not in json.dumps(
            rec_j2["response"], ensure_ascii=False, default=str
        )
        assert submit_count == 2
