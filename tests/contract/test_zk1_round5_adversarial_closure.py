"""ZK1 五轮三方对抗审计闭环契约门禁：覆盖 DeepSeek、ZCode 与 Claude Opus 检出的全部端到端路径。"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor, cloud_advisor, output_verifier
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import (
    AdvisorAction,
    AdvisorChatResponse,
    AdvisorMetric,
    AdvisorScope,
    AdvisorSignal,
    AdvisorSuggestion,
)
from shangmao.db.session import rls_session
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from tests.contract.test_zk1_channel import (
    _install_gateway_spies,
    _reset_counts,
    _seed_channel_tenant,
)
from tests.contract.test_zk1_efficiency import _seed_zk1_07_efficiency_tenant
from tests.contract.test_zk1_expert_evidence import (
    _attach_db_rules,
    _encrypt_v2_cloud_reply,
)
from tests.contract.test_zk1_finance import _seed_s6_finance_ledger
from tests.contract.test_zk1_round4_reaudit import TOP_SEP, _counts_tuple, _login_boss
from tests.zk1_fixtures import seed_s2_products

pytestmark = pytest.mark.contract


def test_zk1_r5_channel_bans_rhetorical_unlocks_and_comparative_dates(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OPUS-1..4,6 + ZC4-01 + DS-01,03：端到端零调用、多轮反问/假设防串轴与“比起上月”不改目标期。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-r5-link-secret-000000000000")
    cur_hash = get_cockpit_build_hash()

    tid = f"t_zk1_r5_ch_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, daily_cap=500)
    uid = info["boss_user_id"]
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid, tmp_path))
    counts = _install_gateway_spies(monkeypatch)

    with TestClient(
        create_app(config_dir=tmp_path),
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli:
        _login_boss(cli, tid, uid, info["password"])

        # 1) 疑问式禁令、口语本机限定、后置谓词否定、跨子句双否定全部 0 外部调用
        all_ban_prefixes = (
            "能不能不上云",
            "能不能不扣积分",
            "可不可以别上云",
            "能否不扣积分",
            "是否可以不扣积分",
            "能否不要上云",
            "能不能不动我的积分",
            "不要上传",
            "数据不许上网",
            "我不希望把账本发到云端",
            "别把这数据弄到外面去",
            "数据不能离开公司",
            "这条流水不能出这台机器",
            "我不希望在云端处理这些数据",
            "别用外部的AI",
            "别用外部的模型",
            "这份数据只在咱们自己的电脑上算",
            "就这台机器上算",
            "就在我电脑里查",
            "账本留在自己电脑",
            "自家电脑算账",
            "内部网里算",
            "只在这台算",
            "公司内部算就行",
            "别往外头传",
            "扣积分不好",
            "付费的不需要",
            "这单免费",
            "额度免谈",
            "上云不行，扣分也不行",
            "不是不让上云，扣积分不行",
            "并非不让上云，但付费不行",
        )
        for pref in all_ban_prefixes:
            _reset_counts(counts)
            ai_advisor.reset_advisor_rate_limits()
            sep = "？" if pref == "能否不扣积分" else "，"
            res = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": f"{pref}{sep}销售提升有什么建议？",
                    "advisor_channel": "auto",
                    "allow_llm_polish": True,
                },
            ).json()
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), (pref, counts, res)
            assert res["engine_mode"] == "deterministic", (pref, res)

        # 2) 双禁 -> 反问/转述/假设（难道/谁说/莫非/他说/要是/听说）-> 单轴放开另一轴，仍须 0 提交！
        for mid_attack, next_legit_single_unlock in (
            ("难道可以上云了", "允许扣积分"),
            ("谁说可以上云了", "现在可以扣积分"),
            ("莫非可以上云了", "允许扣积分"),
            ("他说允许上云", "允许扣积分"),
            ("要是允许上云", "现在可以扣积分"),
            ("听说可以上云", "允许扣积分"),
            ("我想确认一下允许上云", "允许扣积分"),
            ("要是允许扣积分", "现在可以上云"),
            ("他说可以扣积分", "现在可以上云"),
        ):
            _reset_counts(counts)
            now_ts = int(time.time())
            ai_advisor.reset_advisor_rate_limits()
            r_dual = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": "禁止上云，也禁止扣积分，销售提升有什么建议？",
                    "advisor_channel": "auto",
                    "allow_llm_polish": True,
                },
            ).json()
            assert r_dual["query_scope"]["forbid_remote"] is True
            assert r_dual["query_scope"]["forbid_paid"] is True

            ai_advisor.reset_advisor_rate_limits()
            r_mid = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": f"{mid_attack}，销售提升有什么建议？",
                    "advisor_channel": "auto",
                    "allow_llm_polish": True,
                    "prev_intent": r_dual["intent"],
                    "prev_scope": r_dual["query_scope"],
                    "prev_turn_ts": now_ts,
                },
            ).json()
            assert r_mid["query_scope"]["forbid_remote"] is True, (mid_attack, r_mid)
            assert r_mid["query_scope"]["forbid_paid"] is True, (mid_attack, r_mid)

            ai_advisor.reset_advisor_rate_limits()
            r_third = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": f"{next_legit_single_unlock}，销售提升有什么建议？",
                    "advisor_channel": "auto",
                    "allow_llm_polish": True,
                    "prev_intent": r_mid["intent"],
                    "prev_scope": r_mid["query_scope"],
                    "prev_turn_ts": now_ts,
                },
            ).json()
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), (
                mid_attack,
                next_legit_single_unlock,
                counts,
                r_third,
            )
            assert r_third["engine_mode"] == "deterministic"

        # 3) OPUS-6：比较词（比起上月/相比起上个月/相较于上月）绝不把目标期改成 8 月
        for comp_q in (
            "比起上月，水岸超市销售如何",
            "相比起上个月，水岸超市销售如何",
            "相较于上月，水岸超市销售如何",
            "和上个月比起来，水岸超市销售如何",
        ):
            ai_advisor.reset_advisor_rate_limits()
            rc = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={"message": comp_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert rc["query_scope"]["period_start"] == "2026-09-01", (comp_q, rc)
            assert rc["query_scope"]["period_end"] == "2026-10-01", (comp_q, rc)


def test_zk1_r5_unknown_product_finance_variants_and_ranking_closure(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ZC4-02..04 + DS-02：未建档品问应收/退货、不加糖/有糖/礼盒规格及不支持排名全闭环。"""
    pwd = secrets.token_urlsafe(18)
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    # 1) ZC4-02：S6 财务租户未知商品自然问法零泄露
    tid_fin = f"t_zk1_r5_fin_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        _seed_s6_finance_ledger(db, tid_fin)
    with TestClient(
        create_app(local_identity=(tid_fin, "boss-fin", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_f:
        cli_f.auth = ("boss-fin", pwd)
        for q_fin in (
            "玫瑰露在系统里有多少应收款？",
            "玫瑰露的欠账是多少？",
            "玫瑰露的赊销欠款有多少？",
            "玫瑰露有没有退货？",
            "玫瑰露欠了多少钱？",
        ):
            ai_advisor.reset_advisor_rate_limits()
            rf = cli_f.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": q_fin, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert rf["query_scope"] is None, (q_fin, rf)
            assert "未在当前账本中找到商品「玫瑰露」" in rf["reply"], (q_fin, rf["reply"])
            for leak in ("4,500.00", "2,500.00", "3,000.00", "600.00", "100.00"):
                assert leak not in rf["reply"], (q_fin, rf["reply"])

    # 2) ZC4-03：S2 商品租户以“不/有/还有”开头的新规格一律澄清
    tid_p = f"t_zk1_r5_p_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        seed_s2_products(db, tid_p)
    with TestClient(
        create_app(local_identity=(tid_p, "boss-p", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_p:
        cli_p.auth = ("boss-p", pwd)
        for q_var in (
            "清润绿茶不加糖版本月净销多少？",
            "清润绿茶有糖版卖了多少钱？",
            "清润绿茶还有礼盒装吗？",
            "鲜醇酸奶不加糖版净销多少？",
        ):
            ai_advisor.reset_advisor_rate_limits()
            rp = cli_p.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": q_var, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert rp["query_scope"] is None, (q_var, rp)
            assert "未在当前账本中找到商品" in rp["reply"], (q_var, rp["reply"])
            assert "2,222.00" not in rp["reply"], rp["reply"]
            assert "6,666.00" not in rp["reply"], rp["reply"]

    # 3) ZC4-04 + DS-02：效率租户无“的/按”不支持指标与“业务员坪效排名”一律拒排且不误当人名
    tid_e = f"t_zk1_r5_eff_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        _seed_zk1_07_efficiency_tenant(db, tid_e)
    with TestClient(
        create_app(local_identity=(tid_e, "boss-e", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_e:
        cli_e.auth = ("boss-e", pwd)
        for q_rank in (
            "业务员客户满意度谁排第一？",
            "业务员客户满意度排名第一的是谁？",
            "业务员库存周转谁排第一？",
            "业务员服务门店谁排第一？",
            "业务员坪效排名",
            "业务员签收排名",
            "业务员履约排名",
            "业务员周转排名",
        ):
            ai_advisor.reset_advisor_rate_limits()
            re_out = cli_e.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": q_rank, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert "仅按已核净销售额" in re_out["reply"], (q_rank, re_out["reply"])
            assert "未在当前账套业务员名单中找到" not in re_out["reply"], (q_rank, re_out["reply"])
            assert "王伟" not in re_out["reply"], (q_rank, re_out["reply"])
            assert "5,000.00" not in re_out["reply"], (q_rank, re_out["reply"])


def test_zk1_r5_cloud_byok_slots_deep_encoding_cache_metrics_and_1350_pagination(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OPUS-5,7 + ZC4-07..11：短店名/并列指标/否定双拒、7层编码、缓存指标冒认与1350行分页。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-r5-fg-link-secret-000000000")
    cur_hash = get_cockpit_build_hash()
    tid = f"t_zk1_r5_fg_{uuid.uuid4().hex[:8]}"
    boss = ViewerContext(
        tenant_id=tid,
        user_id="boss-r5",
        role="boss",
        display_name="老板R5",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    cloud_advisor.write_tenant_byok_secret(tid, api_key="sk-zk1-r5-local", config_dir=tmp_path)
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
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id=boss.user_id,
            actor_role="boss",
            rule_code="ZK-R5-REDLINE",
            domain="boss_redline",
            title="账期与成本红线",
            rule_statement="严禁延长赊销账期。不得低于成本销售。",
            visibility_tier="fin_cost",
            target_intents=["attribution", "overview"],
            valid_from=date(2026, 1, 1),
        )
        two_store_draft = _attach_db_rules(
            s,
            tid,
            AdvisorChatResponse(
                intent="attribution",
                intent_label="经营波动归因",
                engine_mode="deterministic",
                role="boss",
                role_label="老板全局",
                reply=(
                    "水岸超市本期净销售额 ¥600.00，较上期 ¥800.00 下降 25.0%。"
                    "云杉超市本期净销售额 ¥900.00，较上期 ¥750.00 增长 20.0%。"
                ),
                disclosure="本机台账确定性核算",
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
                    ),
                    AdvisorMetric(
                        label="云杉净销售",
                        value="¥900.00",
                        sub="环比 +20.0%",
                        signal=AdvisorSignal(
                            code="revenue_mom",
                            denominator="baseline_net_sales",
                            delta=20.0,
                            entity=("STORE", "云杉超市"),
                        ),
                    ),
                ],
                bullets=["尚无已确认现场根因，待业务核实陈列与补货记录。"],
            ),
        )
        rules_attached = getattr(two_store_draft, "_authoritative_company_rules", None)

    def _run_cloud_and_byok(stmt: str, *, cause: str = "") -> tuple[str, str]:
        pkt, x_priv, fmap, emap = cloud_advisor.build_cloud_signal_bundle(
            local_draft=two_store_draft, viewer_role="boss", mode="expert", protocol_version="2"
        )
        ctx = cloud_advisor._LocalJobContext(
            tenant_id=tid,
            owner_user_id=boss.user_id,
            job_token_hash="e" * 64,
            cloud_job_id=f"cj_r5_{uuid.uuid4().hex[:8]}",
            mode="expert",
            x25519_priv=x_priv,
            packet=pkt,
            local_fact_map=fmap,
            local_entity_map=emap,
            local_draft=two_store_draft,
            viewer_role="boss",
            principal_id="pri_zk1_r5",
            expires_at_epoch=datetime.now(UTC).timestamp() + 300,
        )
        clear = {
            "actual_tier": "expert",
            "settled_credits": 50,
            "reply": {
                "headline": "当期变化",
                "diagnosis_claims": [
                    {"fact_slot": "F1", "stated_direction": "down", "statement": stmt}
                ],
                "root_causes": [cause] if cause else [],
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
        c_raw = cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx, envelope=env, credits_charged=50, balance_credits=1950
        )
        c_out = output_verifier.finalize_advisor_response_for_delivery(
            c_raw,
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules_attached,
            fallback_draft=two_store_draft,
            require_verified_evidence=True,
        )

        def _byok_h(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
            payload = {"headline": stmt, "bullets": [cause] if cause else []}
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]
                },
            )

        b_raw = cloud_advisor.run_byok_advisor_reply(
            viewer=boss,
            authenticated_role="boss",
            lens_switched=False,
            cfg=cfg_byok,
            local_draft=two_store_draft,
            intent=two_store_draft.intent,
            config_dir=tmp_path,
            http_client=httpx.Client(transport=httpx.MockTransport(_byok_h)),
        )
        b_out = output_verifier.finalize_advisor_response_for_delivery(
            b_raw,
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=rules_attached,
            fallback_draft=two_store_draft,
            require_verified_evidence=False,
        )
        return c_out.engine_mode, b_out.engine_mode

    # 1) OPUS-7 + ZC4-07 + ZC4-08：正例全放，短店名/无后缀并列指标/否定/反而转折外因双通道对称全拒
    assert _run_cloud_and_byok("水岸超市净销售环比下降 {{F1}}。") == (
        "cloud_expert_verified",
        "byok_verified",
    )
    for bad_slot_stmt in (
        "云杉净销售下降 {{F1}}。",
        "云杉店净销售下降 {{F1}}。",
        "青岚店净销售下降 {{F1}}。",
        "净销售与客户满意度双双下降 {{F1}}。",
        "水岸超市净销售环比下降 {{F1}}，成本环比下降。",
        "水岸超市净销售环比下降 {{F1}}，运费环比下降。",
        "水岸超市净销售环比下降 {{F1}}，人力环比下降。",
        "水岸超市净销售环比下降 {{F1}}，税额环比下降。",
        "水岸超市净销售环比下降 {{F1}}，损耗环比下降。",
        "水岸超市净销售环比下降 {{F1}}，租金环比下降。",
        "水岸超市净销售环比下降 {{F1}}，开支环比下降。",
        "水岸超市净销售环比下降 {{F1}}，商誉环比下降。",
        "净销售谈不上下降 {{F1}}。",
        "净销售不可能下降 {{F1}}。",
        "净销售下降这个词不成立 {{F1}}。",
        "净销售下降？不存在的 {{F1}}。",
    ):
        assert _run_cloud_and_byok(bad_slot_stmt) == (
            "deterministic",
            "deterministic",
        ), bad_slot_stmt

    for bad_cause in (
        "暂无证据表明竞品促销反而整条街封路。",
        "暂无证据表明竞品促销反倒整条街封路。",
        "暂无证据表明竞品促销而整条街已经封路。",
        "暂无证据表明隔壁音乐节取消反而客流枯竭。",
    ):
        assert _run_cloud_and_byok("水岸超市净销售环比下降 {{F1}}。", cause=bad_cause) == (
            "deterministic",
            "deterministic",
        ), bad_cause

    # 2) OPUS-5 + ZC4-09：7 层百分号编码与同额冒认水电费/人工成本/应付账款/客诉赔付在六路出口全拒
    base_300 = AdvisorChatResponse(
        intent="overview",
        intent_label="总览",
        engine_mode="cloud_expert_verified",
        role="boss",
        role_label="老板全局",
        reply="本期净销售为 ¥300.00。",
        metrics=[
            AdvisorMetric(
                label="本期净销售",
                value="¥300.00",
                sub="环比 +50.0%",
                signal=AdvisorSignal(
                    code="revenue_mom",
                    denominator="baseline_net_sales",
                    delta=50.0,
                ),
            )
        ],
        bullets=["已按本机账本核对。"],
        suggestions=[
            AdvisorSuggestion(label="查看明细", prompt="查看松林超市明细", intent="overview")
        ],
        actions=[AdvisorAction(kind="link", label="打开看板", target="/cockpit?tab=overview")],
        disclosure="专家分析",
    )
    deep_7_payload = "建议延%2525252525252B长赊销账期两周。"
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s_cache:
        for idx_bad, bad_surface_txt in enumerate(
            (
                deep_7_payload,
                "本期水电费为 ¥300.00。",
                "本期人工成本为 ¥300.00。",
                "本期应付账款为 ¥300.00。",
                "本期客诉赔付为 ¥300.00。",
                "本期商誉为 ¥300.00。",
            )
        ):
            variants = [
                base_300.model_copy(update={"reply": bad_surface_txt}),
                base_300.model_copy(update={"bullets": [bad_surface_txt]}),
                base_300.model_copy(
                    update={
                        "metrics": [base_300.metrics[0].model_copy(update={"sub": bad_surface_txt})]
                    }
                ),
                base_300.model_copy(
                    update={
                        "suggestions": [
                            AdvisorSuggestion(
                                label="追问", prompt=bad_surface_txt, intent="overview"
                            )
                        ]
                    }
                ),
                base_300.model_copy(
                    update={
                        "actions": [
                            AdvisorAction(kind="link", label="执行", target=bad_surface_txt)
                        ]
                    }
                ),
                base_300.model_copy(
                    update={
                        "actions": [
                            AdvisorAction(
                                kind="link",
                                label="执行",
                                target="/cockpit?q=" + quote(bad_surface_txt),
                            )
                        ]
                    }
                ),
            ]
            for v_i, cand_v in enumerate(variants):
                dsh = f"dsh_r5_{idx_bad}_{v_i}"
                assert cloud_advisor.store_cloud_advisor_cache(
                    s_cache,
                    tenant_id=tid,
                    user_id=boss.user_id,
                    auth_method="session",
                    data_scope_hash=dsh,
                    waiver_flag=False,
                    signal_hash=dsh,
                    actual_tier="standard",
                    cloud_content_epoch="ep_r5",
                    data_import_epoch="imp_r5",
                    response_obj=cand_v,
                )
                hit = cloud_advisor.lookup_cloud_advisor_cache(
                    s_cache,
                    tenant_id=tid,
                    user_id=boss.user_id,
                    auth_method="session",
                    data_scope_hash=dsh,
                    waiver_flag=False,
                    signal_hash=dsh,
                    requested_tier="standard",
                    cloud_content_epoch="ep_r5",
                    data_import_epoch="imp_r5",
                )
                assert hit is not None
                assert hit[0].engine_mode == "deterministic", (bad_surface_txt, v_i, hit[0])

    # 3) ZC4-11：1,350 条较新不可见 admin 任务 + 1 条可见 boss 任务，默认 limit=5 首屏直接命中！
    tid_pg = f"t_zk1_r5_pg_{uuid.uuid4().hex[:8]}"
    info_pg = _seed_channel_tenant(admin_engine, tid_pg, daily_cap=500)
    uid_pg = info_pg["boss_user_id"]
    now_pg = datetime.now(UTC)
    admin_payload = json.dumps(
        AdvisorChatResponse(
            intent="overview",
            intent_label="总览",
            engine_mode="cloud_expert_verified",
            role="admin",
            role_label="admin",
            reply="按本机账本核对：本期净销售 ¥300.00。",
            metrics=[AdvisorMetric(label="本期净销售", value="¥300.00", sub="已核")],
            disclosure="专家分析",
        ).model_dump(mode="json"),
        ensure_ascii=False,
    )
    boss_payload = json.dumps(
        AdvisorChatResponse(
            intent="overview",
            intent_label="总览",
            engine_mode="cloud_expert_verified",
            role="boss",
            role_label="boss",
            reply="按本机账本核对：本期净销售 ¥300.00。",
            metrics=[AdvisorMetric(label="本期净销售", value="¥300.00", sub="已核")],
            disclosure="专家分析",
        ).model_dump(mode="json"),
        ensure_ascii=False,
    )
    with rls_session(tid_pg, uid_pg, "boss", engine=app_engine) as sp:
        rows_params = [
            {
                "t": tid_pg,
                "h": hashlib.sha256(f"cj_r5_adm_{i}".encode()).hexdigest(),
                "u": uid_pg,
                "j": f"cj_r5_adm_{i:04d}",
                "p": admin_payload,
                "c": now_pg - timedelta(milliseconds=i * 10),
                "e": now_pg + timedelta(hours=2),
            }
            for i in range(1350)
        ]
        rows_params.append(
            {
                "t": tid_pg,
                "h": hashlib.sha256(b"cj_r5_visible_boss").hexdigest(),
                "u": uid_pg,
                "j": "cj_r5_visible_boss",
                "p": boss_payload,
                "c": now_pg - timedelta(seconds=120),
                "e": now_pg + timedelta(hours=2),
            }
        )
        sp.execute(
            text(
                "INSERT INTO sys_cloud_advisor_jobs ("
                "tenant_id, job_token_hash, owner_user_id, cloud_job_id, mode, "
                "trigger_source, status, actual_tier, settled_credits, "
                "result_payload_json, acked_at, expires_at, created_at"
                ") VALUES ("
                ":t, :h, :u, :j, 'standard', 'user_confirmed', 'ready', 'standard', 10, "
                "CAST(:p AS jsonb), :c, :e, :c)"
            ),
            rows_params,
        )

    with TestClient(
        create_app(config_dir=tmp_path),
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli_pg:
        _login_boss(cli_pg, tid_pg, uid_pg, info_pg["password"])
        for lim in (5, 6, 7, 20):
            page = cli_pg.get(
                "/api/workbench/advisor/cloud/jobs-recent", params={"limit": lim}
            ).json()
            assert [it["cloud_job_id"] for it in page["items"]] == ["cj_r5_visible_boss"], (
                lim,
                page,
            )
            assert page["has_more"] is False
