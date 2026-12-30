"""ZK1 七轮全闭世界白名单端到端门禁：通道锁轴/尾问/直授、比较期、商品熔断与缓存。"""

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


def test_zk1_r7_channel_refusals_tag_questions_and_adverbial_unlocks(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DS-R6-1 + R6-01/02 + OPUS-R6-1/8：端到端零外发、尾问伪解禁保持锁死与副词直授恢复。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-r7-link-secret-000000000000")
    cur_hash = get_cockpit_build_hash()

    tid = f"t_zk1_r7_ch_{uuid.uuid4().hex[:8]}"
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
            "上云，想都别想",
            "上云？想都别想",
            "上云，这个不行",
            "上云，我看不行",
            "扣积分，我看不行",
            "扣积分，这事儿免了",
            "上云这件事，我看还是算了吧",
            "上云，不必了",
            "上云这件事，我个人角度讲，免了",
            "扣积分这回事，我们财务讲了，免谈",
            "云端这个事，经过慎重考虑，算了",
            "全部在本地电脑上算",
            "一切都在本地电脑上处理",
            "别用网上的模型",
            "别用网络上的模型",
            "别调用海外的模型",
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

        # 带逗号尾问伪解禁不得清锁，而“明确允许上云”必须正常恢复解锁
        r_lock = cli.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={"message": "禁止上云，销售提升有什么建议？", "advisor_channel": "auto"},
        ).json()
        assert r_lock["query_scope"]["forbid_remote"] is True
        now = int(time.time())
        for fake_q in (
            "可以上云，行吗？销售提升有什么建议？",
            "现在可以上云，你确认一下？销售提升有什么建议？",
            "同意上云，没问题吧？销售提升有什么建议？",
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

        _reset_counts(counts)
        r_real_unlock = cli.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "明确允许上云，销售提升有什么建议？",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
                "prev_intent": r_lock["intent"],
                "prev_scope": r_lock["query_scope"],
                "prev_turn_ts": now,
            },
        ).json()
        assert r_real_unlock["query_scope"]["forbid_remote"] is False
        assert counts["cloud_submit"] == 1


def test_zk1_r7_comparative_dates_product_scope_fuse_and_tangjiuhui_no_overblock(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-05/06/10 + OPUS-R6-5/6：比较基准三明治保期、未知品正向熔断与“成都糖酒会”不误伤。"""
    pwd = secrets.token_urlsafe(18)
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid_s1 = f"t_zk1_r7_s1_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        seed_s1_two_stores_two_months(db, tid_s1)
    with TestClient(
        create_app(local_identity=(tid_s1, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_s1:
        cli_s1.auth = ("boss", pwd)
        for cmp_q in (
            "比起上月，水岸超市销售如何",
            "较之上月，水岸超市销售如何",
            "上个月为基准，水岸超市销售如何",
            "上月作为参照，水岸超市销售如何",
            "拿上月当基准，水岸超市销售如何",
            "按上个月口径，水岸超市销售如何",
            "照上月来看，水岸超市销售如何",
            "以上月水平为基准，水岸超市销售如何",
            "上月同期对比下来，水岸超市销售如何",
            "上月的对比，水岸超市销售如何",
            "上月的数据对比一下，水岸超市销售如何",
            "按上月水平来比较，水岸超市销售如何",
            "同上周表现比，水岸超市销售如何",
            "上个账期相比，水岸超市销售如何",
        ):
            ai_advisor.reset_advisor_rate_limits()
            r_cmp = cli_s1.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": cmp_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert r_cmp["query_scope"]["period_start"] == "2026-09-01", (cmp_q, r_cmp)
            assert "600.00" in r_cmp["reply"], (cmp_q, r_cmp)

        ai_advisor.reset_advisor_rate_limits()
        r_prev = cli_s1.post(
            "/api/workbench/advisor/chat",
            params={**TOP_SEP, "local": 1},
            json={
                "message": "水岸超市上月销售如何",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        ).json()
        assert r_prev["query_scope"]["period_start"] == "2026-08-01"

    tid_fin = f"t_zk1_r7_fin_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        _seed_s6_finance_ledger(db, tid_fin)
    with TestClient(
        create_app(local_identity=(tid_fin, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_fin:
        cli_fin.auth = ("boss", pwd)
        for unk_q in (
            "玫瑰露营收多少",
            "玫瑰露营业额是多少",
            "玫瑰露利润是多少",
            "玫瑰露成交过吗",
            "玫瑰露有没有进过货",
            "玫瑰露有没有欠钱",
            "玫瑰露现在有多少人在催款",
            "玫瑰露那笔账收回来没",
            "玫瑰露收到钱了么",
            "玫瑰露的账期多久",
            "玫瑰露欠不欠钱",
            "玫瑰露的欠条有多少张",
            "玫瑰露对方还了么",
            "玫瑰露的账还能收回来吗",
            "玫瑰露压了多少货款",
            "玫瑰露我们欠它多少钱",
            "玫瑰露账上还挂着多少",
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

    tid_s2 = f"t_zk1_r7_s2_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        seed_s2_products(db, tid_s2)
    with TestClient(
        create_app(local_identity=(tid_s2, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_s2:
        cli_s2.auth = ("boss", pwd)
        ai_advisor.reset_advisor_rate_limits()
        r_ok_prod = cli_s2.post(
            "/api/workbench/advisor/chat",
            params={**TOP_SEP, "local": 1},
            json={
                "message": "清润绿茶有没有参加今年的成都糖酒会？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        ).json()
        assert "未在当前账本中找到商品" not in r_ok_prod["reply"]
        assert "2,222.00" in r_ok_prod["reply"]

        ai_advisor.reset_advisor_rate_limits()
        r_var_prod = cli_s2.post(
            "/api/workbench/advisor/chat",
            params={**TOP_SEP, "local": 1},
            json={
                "message": "清润绿茶有没有做过今年的节日礼盒？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        ).json()
        assert "未在当前账本中找到商品" in r_var_prod["reply"]
        assert "2,222" not in r_var_prod["reply"]


def test_zk1_r7_dual_slot_cross_punct_refutation_and_pg_cache_token_subject(
    app_engine, tmp_path: Path
) -> None:
    """R6-03/04/07 + OPUS-R6-2/4：双通道跨标点/书面否认拒绝与 PG 缓存跨标点/涨跌/并列归属核对。"""
    tid = f"t_zk1_r7_ev_{uuid.uuid4().hex[:8]}"
    boss = ViewerContext(
        tenant_id=tid,
        user_id="boss-r7",
        role="boss",
        display_name="老板",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    cloud_advisor.write_tenant_byok_secret(tid, api_key="sk-r7-local", config_dir=tmp_path)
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
            rule_code="ZK-R7-001",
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
            cloud_job_id=f"cj_r7_{uuid.uuid4().hex[:10]}",
            mode="expert",
            x25519_priv=x_priv,
            packet=pkt,
            local_fact_map=fmap,
            local_entity_map=emap,
            local_draft=draft,
            viewer_role="boss",
            principal_id="pri-r7",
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
        "水岸超市净销售下降，这根本不可能 {{F1}}。",
        "水岸超市净销售下降，纯属扯淡 {{F1}}。",
        "水岸超市净销售下降这回事纯属扯淡 {{F1}}。",
        "水岸超市净销售下降。纯属扯淡 {{F1}}。",
        "水岸超市净销售下降（纯属扯淡）{{F1}}。",
        "听说水岸超市净销售下降 {{F1}}。",
        "水岸超市净销售下降，这观点我不同意 {{F1}}。",
        "水岸超市净销售下降，我看未必 {{F1}}。",
        "水岸超市净销售下降纯属臆断 {{F1}}。",
        "水岸超市净销售下降是误读 {{F1}}。",
        "水岸超市净销售下降大错特错 {{F1}}。",
        "水岸超市净销售下降显然不对 {{F1}}。",
        "水岸超市净销售下降立不住脚 {{F1}}。",
        "水岸超市净销售下降我不信 {{F1}}。",
        "水岸超市净销售下降有待核实 {{F1}}。",
        "水岸超市净销售下降只是表面现象 {{F1}}。",
        "水岸超市净销售下降言之过早 {{F1}}。",
    ):
        assert _run_dual(bad_slot) == ("deterministic", "deterministic"), bad_slot

    for bad_rc in (
        "暂无证据表明隔壁修路，门店生意冷清了很多。",
        "暂无证据表明隔壁修路，整条街冷冷清清。",
        "暂无证据表明道路施工造成客流骤降。",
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
                "本期广告费，¥300.00。",
                "本期广告费，合计 ¥300.00。",
                "本期水电费。¥300.00。",
                "本期水电费\n¥300.00。",
                "本期水电费增长到 ¥300.00。",
                "本期广告费增加了 ¥300.00。",
                "本期招待费净增 ¥300.00。",
                "本期负债增加 ¥300.00。",
                "本期水电费与净销售 ¥300.00。",
            )
        ):
            dsh = f"dsh_r7_{idx}"
            assert cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                actual_tier="expert",
                cloud_content_epoch="ep_r7",
                data_import_epoch="imp_r7",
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
                cloud_content_epoch="ep_r7",
                data_import_epoch="imp_r7",
            )
            assert hit is not None, (bad_rep, hit)
            assert hit[0].engine_mode == "deterministic", (bad_rep, hit)
