"""ZK1 八轮真闭世界契约端到端门禁：跨理由否决/跨句尾问、复合比较期、逗号商品话题与无单位缓存。"""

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
from tests.zk1_fixtures import seed_s1_two_stores_two_months, seed_s2_products

pytestmark = pytest.mark.contract


def test_zk1_r8_channel_reason_refusals_cross_sent_tags_and_benign_brevity(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DS-R7-2 + R7-07/08/09 + OPUS-RL5-1..4：端到端零外发、跨句尾问保持锁死与文风修饰词不误锁。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-r8-link-secret-000000000000")
    cur_hash = get_cockpit_build_hash()

    tid = f"t_zk1_r8_ch_{uuid.uuid4().hex[:8]}"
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
            "上云这件事，我们生意本来就难做，还是算了吧",
            "扣积分这事，我们利润本来就薄，还是算了吧",
            "扣积分这件事，门店现在成本压力大，我觉得算了",
            "上云，我担心销售数据，还是算了",
            "上云，还是别了吧",
            "上云，别了吧",
            "扣积分，还是别了吧",
            "上云，我看还是别了",
            "上云，打住",
            "上云，先不谈",
            "上云，先不提了",
            "上云，我劝你还是打消这个念头",
            "上云，我看这事儿黄了",
            "扣积分这个事，财务不批",
            "全部通通在本地电脑里算",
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
            assert res["query_scope"] is not None, (ban_p, res)

        # 合法文风修饰词（不用太复杂）绝不误锁云端请求
        _reset_counts(counts)
        r_benign = cli.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "用云端专家分析水岸超市销售，不用太复杂，销售提升有什么建议？",
                "advisor_channel": "auto",
                "allow_llm_polish": False,
            },
        ).json()
        assert r_benign["query_scope"]["forbid_remote"] is False
        assert counts["cloud_submit"] == 1

        # 锁死后：句号/分号/同步类尾问均不得清锁，而延续祈使/文风词直授必须正常恢复
        r_lock = cli.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={"message": "禁止上云，销售提升有什么建议？", "advisor_channel": "auto"},
        ).json()
        assert r_lock["query_scope"]["forbid_remote"] is True
        now = int(time.time())
        for fake_q in (
            "可以上云。行吗？销售提升有什么建议？",
            "可以上云；行吗？销售提升有什么建议？",
            "可以上云，销售数据能同步吗？销售提升有什么建议？",
            "可以上云，销售那边 ok 吗？销售提升有什么建议？",
            "可以上云，销售数据这块能行？销售提升有什么建议？",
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
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), fake_q
            assert r_fake["query_scope"]["forbid_remote"] is True, fake_q

        for ok_unlock_q in (
            "明确允许上云，继续吧，销售提升有什么建议？",
            "明确允许上云，不用多说，销售提升有什么建议？",
            "再次确认允许上云，销售提升有什么建议？",
        ):
            _reset_counts(counts)
            r_ok_u = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": ok_unlock_q,
                    "advisor_channel": "auto",
                    "allow_llm_polish": True,
                    "prev_intent": r_lock["intent"],
                    "prev_scope": r_lock["query_scope"],
                    "prev_turn_ts": now,
                },
            ).json()
            assert r_ok_u["query_scope"]["forbid_remote"] is False, ok_unlock_q
            assert counts["cloud_submit"] == 1, ok_unlock_q


def test_zk1_r8_stacked_comparative_dates_comma_product_fuse_and_spec_inquiry(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DS-R7-3 + R7-01/02/09：复合比较基准保期、逗号商品话题与余货熔断、商品属性问句不误拦。"""
    pwd = secrets.token_urlsafe(18)
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid_s1 = f"t_zk1_r8_s1_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        seed_s1_two_stores_two_months(db, tid_s1)
    with TestClient(
        create_app(local_identity=(tid_s1, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_s1:
        cli_s1.auth = ("boss", pwd)
        for cmp_q in (
            "以上月平均水平衡量，水岸超市销售如何",
            "上月当成基准，水岸超市销售如何",
            "拿上月当成基准，水岸超市销售如何",
            "把上月当成参照，水岸超市销售如何",
            "上月同期数据对比，水岸超市销售如何",
            "上个月同期数据对比下来，水岸超市销售如何",
            "上月同期的数据比较下来，水岸超市销售如何",
        ):
            ai_advisor.reset_advisor_rate_limits()
            r_cmp = cli_s1.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": cmp_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert r_cmp["query_scope"]["period_start"] == "2026-09-01", (cmp_q, r_cmp)
            assert "600.00" in r_cmp["reply"], (cmp_q, r_cmp)

    tid_fin = f"t_zk1_r8_fin_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        _seed_s6_finance_ledger(db, tid_fin)
    with TestClient(
        create_app(local_identity=(tid_fin, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_fin:
        cli_fin.auth = ("boss", pwd)
        for unk_q in (
            "玫瑰露，营收多少",
            "玫瑰露，营业额是多少",
            "玫瑰露还剩多少",
            "玫瑰露还有货吗",
            "玫瑰露还有多少货",
            "玫瑰露出过货吗",
            "玫瑰露好卖吗",
        ):
            ai_advisor.reset_advisor_rate_limits()
            r_unk = cli_fin.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": unk_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert r_unk["query_scope"] is None, (unk_q, r_unk)
            assert "未在当前账本中找到商品" in r_unk["reply"], (unk_q, r_unk)
            for leak_num in ("4,500", "3,000", "600.00", "100.00"):
                assert leak_num not in r_unk["reply"], (unk_q, r_unk["reply"])

    tid_s2 = f"t_zk1_r8_s2_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        seed_s2_products(db, tid_s2)
    with TestClient(
        create_app(local_identity=(tid_s2, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_s2:
        cli_s2.auth = ("boss", pwd)
        for attr_q in (
            "清润绿茶含糖量是多少？",
            "清润绿茶有哪些口味？",
            "清润绿茶香型是什么？",
        ):
            ai_advisor.reset_advisor_rate_limits()
            r_attr = cli_s2.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": attr_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert "未在当前账本中找到商品" not in r_attr["reply"], (attr_q, r_attr)
            assert "2,222.00" in r_attr["reply"], (attr_q, r_attr)


def test_zk1_r8_dual_slot_skepticism_passive_causal_and_pg_cache_unitless(
    app_engine, tmp_path: Path
) -> None:
    """R7-03/05/06 + OPUS-RL3：双通道整句怀疑/传闻/被动因果拒绝与 PG 缓存无单位/中文数字核对。"""
    tid = f"t_zk1_r8_ev_{uuid.uuid4().hex[:8]}"
    boss = ViewerContext(
        tenant_id=tid,
        user_id="boss-r8",
        role="boss",
        display_name="老板",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    cloud_advisor.write_tenant_byok_secret(tid, api_key="sk-r8-local", config_dir=tmp_path)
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
            rule_code="ZK-R8-001",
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
            job_token_hash="e" * 64,
            cloud_job_id=f"cj_r8_{uuid.uuid4().hex[:10]}",
            mode="expert",
            x25519_priv=x_priv,
            packet=pkt,
            local_fact_map=fmap,
            local_entity_map=emap,
            local_draft=draft,
            viewer_role="boss",
            principal_id="pri-r8",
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
                    "choices": [{"message": {"content": json.dumps(body_obj, ensure_ascii=False)}}]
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

    assert _run_dual("水岸超市净销售环比下降 {{F1}}。") == (
        "cloud_expert_verified",
        "byok_verified",
    )
    for bad_slot in (
        "水岸超市净销售下降，我对此表示怀疑 {{F1}}。",
        "水岸超市净销售下降，这个数据根本对不上 {{F1}}。",
        "水岸超市净销售下降，我看，纯属扯淡 {{F1}}。",
        "水岸超市净销售下降，经过核对，纯属扯淡 {{F1}}。",
        "水岸超市净销售下降，恐怕未必 {{F1}}。",
        "水岸超市净销售下降，这结论下得太早 {{F1}}。",
        "水岸超市净销售下降，这事儿不靠谱 {{F1}}。",
        "水岸超市净销售下降，我觉得悬 {{F1}}。",
        "水岸超市净销售下降，我持怀疑态度 {{F1}}。",
        "如传闻所言，水岸超市净销售下降 {{F1}}。",
    ):
        assert _run_dual(bad_slot) == ("deterministic", "deterministic"), bad_slot

    for bad_rc in (
        "暂无证据表明竞品促销，生意不好做。",
        "暂无证据表明竞品促销，客流直接掉了一半。",
        "建议关注隔壁修路造成的生意少了一大半。",
        "暂无确凿证据表明竞品降价，顾客被他们撬走了。",
        "暂无证据表明隔壁修路，顾客都被隔壁撬跑了。",
        "没有证据显示竞品促销，客人被他们拉走了。",
        "暂无证据表明竞品促销，客人全被抢跑了。",
        "暂无证据表明疫情，生意被人做黄了。",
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
                "本期广告费300。",
                "本期广告费：300。",
                "本期水电费三百元。",
                "本期广告费 9,800.00 盾。",
                "本期商誉跟净销售一样都是 ¥300.00。",
            )
        ):
            dsh = f"dsh_r8_{idx}"
            assert cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                actual_tier="expert",
                cloud_content_epoch="ep_r8",
                data_import_epoch="imp_r8",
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
                cloud_content_epoch="ep_r8",
                data_import_epoch="imp_r8",
            )
            assert hit is not None, (bad_rep, hit)
            assert hit[0].engine_mode == "deterministic", (bad_rep, hit)
