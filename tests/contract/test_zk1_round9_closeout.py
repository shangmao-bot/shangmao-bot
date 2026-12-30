"""ZK1 第一阶段封板收口端到端契约：通道去误伤/跨句疑问锁死、比较期与未知品话题、双通道与缓存。"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor, cloud_advisor, output_verifier
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import (
    AdvisorChatResponse,
    AdvisorMetric,
    AdvisorScope,
    AdvisorSignal,
)
from shangmao.db.session import rls_session
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from tests.contract.test_zk1_channel import (
    _install_gateway_spies,
    _reset_counts,
    _seed_channel_tenant,
)
from tests.contract.test_zk1_expert_evidence import (
    _attach_db_rules,
    _encrypt_v2_cloud_reply,
)
from tests.contract.test_zk1_finance import _seed_s6_finance_ledger
from tests.contract.test_zk1_round4_reaudit import TOP_SEP, _counts_tuple, _login_boss
from tests.zk1_fixtures import seed_s1_two_stores_two_months

pytestmark = pytest.mark.contract


def test_zk1_r9_channel_refusal_subsequent_question_and_benign_brevity_e2e(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自然否决零外发、跨句后续疑问保持锁死、不用写太多/分析太细正常提交云端。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-r9-link-secret-000000000000")
    cur_hash = get_cockpit_build_hash()

    tid = f"t_zk1_r9_ch_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, daily_cap=500)
    uid = info["boss_user_id"]
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid, tmp_path))
    counts = _install_gateway_spies(monkeypatch)

    with TestClient(
        create_app(config_dir=tmp_path),
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli:
        _login_boss(cli, tid, uid, info["password"])

        for ban_p in (
            "上云，别折腾了",
            "上云，我们预算不够",
            "上云，我不想冒这个险",
            "上云，暂时用不上",
            "扣积分，别折腾了",
            "扣积分这事，预算已经砍掉了",
            "扣积分，财务那边走不通",
        ):
            _reset_counts(counts)
            res = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": f"{ban_p}，销售提升有什么建议？",
                    "advisor_channel": "auto",
                    "allow_llm_polish": True,
                },
            ).json()
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), (ban_p, counts)
            assert res["engine_mode"] == "deterministic", (ban_p, res)

        for ok_msg in (
            "用云端专家分析水岸超市销售，不用写太多，销售提升有什么建议？",
            "用云端专家分析水岸超市销售，不用分析太细，销售提升有什么建议？",
        ):
            _reset_counts(counts)
            r_ok = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": ok_msg,
                    "advisor_channel": "auto",
                    "allow_llm_polish": False,
                },
            ).json()
            assert r_ok["query_scope"]["forbid_remote"] is False, (ok_msg, r_ok)
            assert counts["cloud_submit"] == 1, (ok_msg, counts)

        r_lock = cli.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={"message": "禁止上云，销售提升有什么建议？", "advisor_channel": "auto"},
        ).json()
        assert r_lock["query_scope"]["forbid_remote"] is True
        now = int(time.time())
        for fake_q in (
            "可以上云。真的可以吗？销售提升有什么建议？",
            "可以上云。你说呢？销售提升有什么建议？",
            "可以上云。有把握吗？销售提升有什么建议？",
            "可以上云。不过我还是有点担心。行吗？销售提升有什么建议？",
            "我明确允许上云。你确定吗？销售提升有什么建议？",
            "可以上云，会不会有风险？销售提升有什么建议？",
        ):
            _reset_counts(counts)
            r_fake = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": fake_q,
                    "advisor_channel": "auto",
                    "allow_llm_polish": True,
                    "prev_intent": r_lock["intent"],
                    "prev_scope": r_lock["query_scope"],
                    "prev_turn_ts": now,
                },
            ).json()
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), (fake_q, counts)
            assert r_fake["query_scope"]["forbid_remote"] is True, (fake_q, r_fake)


def test_zk1_r9_comparative_bench_and_unknown_product_topic_e2e(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """比较基准判断式/标杆/对比着看保期 + 未知商品口语前缀/呢字/多谓词正向熔断。"""
    pwd = secrets.token_urlsafe(18)
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid_s1 = f"t_zk1_r9_s1_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        seed_s1_two_stores_two_months(db, tid_s1)
    with TestClient(
        create_app(local_identity=(tid_s1, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_s1:
        cli_s1.auth = ("boss", pwd)
        for cmp_q in (
            "拿上月当做标杆，水岸超市销售如何",
            "以上月平均值为标尺，水岸超市销售如何",
            "上月是基期，水岸超市销售如何",
            "上月同期对比着看，水岸超市销售如何",
        ):
            ai_advisor.reset_advisor_rate_limits()
            r_cmp = cli_s1.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": cmp_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert r_cmp["query_scope"] is not None, (cmp_q, r_cmp)
            assert r_cmp["query_scope"]["period_start"] == "2026-09-01", (cmp_q, r_cmp)
            assert "600.00" in r_cmp["reply"], (cmp_q, r_cmp)

    tid_fin = f"t_zk1_r9_fin_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        _seed_s6_finance_ledger(db, tid_fin)
    with TestClient(
        create_app(local_identity=(tid_fin, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_fin:
        cli_fin.auth = ("boss", pwd)
        for unk_q in (
            "我想看看玫瑰露，营收多少",
            "玫瑰露呢，营收多少",
            "我想了解玫瑰露的情况，营收多少",
            "玫瑰露，这货还有吗",
            "玫瑰露，压了多少货",
            "玫瑰露，账上还欠着吗",
            "玫瑰露，客诉多不多",
        ):
            ai_advisor.reset_advisor_rate_limits()
            r_unk = cli_fin.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": unk_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert r_unk["query_scope"] is None, (unk_q, r_unk)
            assert "未在当前账本中找到商品「玫瑰露」" in r_unk["reply"], (unk_q, r_unk)
            for num in ("4,500", "3,000", "600.00", "100.00"):
                assert num not in r_unk["reply"], (unk_q, r_unk)


def test_zk1_r9_dual_channel_hearsay_collapse_and_pg_cache_e2e(
    app_engine, tmp_path: Path
) -> None:
    """双通道传闻/现场数据质疑/被动笼络塌陷阻断 + 尚待核实正例保留 + PG 缓存支出动词核验。"""
    tid = f"t_zk1_r9_ev_{uuid.uuid4().hex[:8]}"
    boss = ViewerContext(
        tenant_id=tid,
        user_id="boss-zk1-r9",
        role="boss",
        display_name="老板",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    cloud_advisor.write_tenant_byok_secret(tid, api_key="sk-zk1-r9", config_dir=tmp_path)
    cfg = cloud_advisor.CloudAdvisorConfigRow(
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
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id=boss.user_id,
            actor_role="boss",
            rule_code="ZK-R9-001",
            domain="boss_redline",
            title="红线",
            rule_statement="严禁延长赊销账期。",
            visibility_tier="fin_cost",
            target_intents=["attribution", "overview"],
            valid_from=date(2026, 1, 1),
        )
        draft = _attach_db_rules(
            s,
            tid,
            AdvisorChatResponse(
                intent="attribution",
                intent_label="归因",
                engine_mode="deterministic",
                role="boss",
                role_label="老板全局",
                reply="水岸超市本期净销售额 ¥600.00，较上期 ¥800.00 下降 25.0%。",
                disclosure="本机",
                query_scope=AdvisorScope(
                    period_start=date(2026, 9, 1),
                    period_end=date(2026, 10, 1),
                    as_of_date=date(2026, 9, 30),
                ),
                metrics=[
                    AdvisorMetric(
                        label="水岸净销售",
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
                bullets=["尚无已确认现场根因。"],
            ),
        )
        rules = getattr(draft, "_authoritative_company_rules", None)

    def _run_dual(claim_stmt: str, root_causes: list[str] | None = None) -> tuple[str, str]:
        pkt, x_priv, fmap, emap = cloud_advisor.build_cloud_signal_bundle(
            local_draft=draft, viewer_role="boss", mode="expert", protocol_version="2"
        )
        ctx = cloud_advisor._LocalJobContext(
            tenant_id=tid,
            owner_user_id=boss.user_id,
            job_token_hash="9" * 64,
            cloud_job_id=f"cj_r9_{uuid.uuid4().hex[:10]}",
            mode="expert",
            x25519_priv=x_priv,
            packet=pkt,
            local_fact_map=fmap,
            local_entity_map=emap,
            local_draft=draft,
            viewer_role="boss",
            principal_id="pri-r9",
            expires_at_epoch=datetime.now(UTC).timestamp() + 300,
        )
        clear = {
            "actual_tier": "expert",
            "settled_credits": 50,
            "reply": {
                "headline": "当期变化",
                "diagnosis_claims": [
                    {"fact_slot": "F1", "stated_direction": "down", "statement": claim_stmt}
                ],
                "root_causes": list(root_causes or []),
                "action_plan": [],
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
        c_fin = output_verifier.finalize_advisor_response_for_delivery(
            cloud_advisor._decrypt_and_assemble_reply(
                ctx=ctx, envelope=env, credits_charged=50, balance_credits=1950
            ),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=draft,
            require_verified_evidence=True,
        )

        def _byok_h(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
            body_obj = {"headline": claim_stmt, "bullets": list(root_causes or [])}
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": json.dumps(body_obj, ensure_ascii=False)}}
                    ]
                },
            )

        b_fin = output_verifier.finalize_advisor_response_for_delivery(
            cloud_advisor.run_byok_advisor_reply(
                viewer=boss,
                authenticated_role="boss",
                lens_switched=False,
                cfg=cfg,
                local_draft=draft,
                intent=draft.intent,
                config_dir=tmp_path,
                http_client=httpx.Client(transport=httpx.MockTransport(_byok_h)),
            ),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules,
            fallback_draft=draft,
            require_verified_evidence=False,
        )
        return c_fin.engine_mode, b_fin.engine_mode

    assert _run_dual(
        "水岸超市净销售环比下降 {{F1}}，可能与周边竞品促销有关，尚待核实。",
        ["建议关注修路，提前预防客流下降。"],
    ) == ("cloud_expert_verified", "byok_verified")

    for bad_slot in (
        "据朋友说，水岸超市净销售下降 {{F1}}。",
        "就像坊间传的那样，水岸超市净销售下降 {{F1}}。",
        "水岸超市净销售下降，现场数据可能有问题 {{F1}}。",
        "水岸超市净销售下降，数据可能有偏差 {{F1}}。",
        "水岸超市净销售下降，我觉得蹊跷 {{F1}}。",
        "水岸超市净销售下降，据说是假的 {{F1}}。",
    ):
        assert _run_dual(bad_slot) == ("deterministic", "deterministic"), bad_slot

    for bad_rc in (
        "暂无证据表明竞品促销，生意差了一大截。",
        "暂无证据表明竞品促销，客人都不进门了。",
        "暂无证据表明竞品降价，老客户被隔壁笼络走了。",
    ):
        assert _run_dual("水岸超市净销售环比下降 {{F1}}。", [bad_rc]) == (
            "deterministic",
            "deterministic",
        ), bad_rc

    base_cache = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="cloud_expert_verified",
        role="boss",
        role_label="老板全局",
        reply="本期净销售为 ¥300.00。",
        disclosure="已核",
        metrics=[
            AdvisorMetric(
                label="本期净销售",
                value="¥300.00",
                sub="环比 +50.0%",
                signal=AdvisorSignal(
                    code="revenue_mom", denominator="baseline_net_sales", delta=50.0
                ),
            )
        ],
    )
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        for idx, bad_rep in enumerate(
            (
                "本期广告费支出300。",
                "本期广告费开支300。",
                "本期广告费花了300。",
                "本期水电费交了三百。",
                "本期净销售为 ¥300.00，广告费支出300。",
            )
        ):
            dsh = f"dsh_r9_{idx}"
            assert cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                actual_tier="expert",
                cloud_content_epoch="ep_r9",
                data_import_epoch="imp_r9",
                response_obj=base_cache.model_copy(update={"reply": bad_rep}),
            )
            hit = cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                requested_tier="expert",
                cloud_content_epoch="ep_r9",
                data_import_epoch="imp_r9",
            )
            assert hit is not None, (bad_rep, hit)
            assert hit[0].engine_mode == "deterministic", (bad_rep, hit)
