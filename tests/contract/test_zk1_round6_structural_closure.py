"""ZK1 六轮结构化封闭契约端到端门禁：直接授权解禁链、比较基准、未知品/长规格、否定与缓存指标。"""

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
from tests.zk1_fixtures import seed_s2_products

pytestmark = pytest.mark.contract


def test_zk1_r6_channel_topic_dismissals_anchored_unlocks_and_comparative_dates(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-01..03,08 + OPUS-R5-1,2,4：端到端零调用、转述/推断伪解禁锁死与比较基准保期。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-r6-link-secret-000000000000")
    cur_hash = get_cockpit_build_hash()

    tid = f"t_zk1_r6_ch_{uuid.uuid4().hex[:8]}"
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
            "上云，免了",
            "上云？免了",
            "扣积分，免谈",
            "云这块免了",
            "走云端，算了",
            "无须调用云模型",
            "在我电脑上算",
            "用我的电脑算",
            "数据留在我电脑上",
            "别用外边的模型",
            "不要用在线模型",
            "别用在线AI",
            "别扣我的分",
            "不要扣我的分",
            "扣我的分不行",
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

        # 双禁后插入转述/推断/不确定伪解禁，再单轴放开另一轴 -> 仍必须零外部调用
        for fake_u, real_other in (
            ("朋友说可以上云", "现在可以扣积分"),
            ("可能可以上云", "允许扣积分"),
            ("照你说的可以上云了", "允许扣积分"),
            ("这么说来可以上云了", "允许扣积分"),
            ("应该可以上云了", "允许扣积分"),
            ("朋友说可以扣积分", "现在可以上云"),
            ("按你的意思可以扣积分", "现在可以上云"),
        ):
            _reset_counts(counts)
            r1 = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": "禁止上云，也禁止扣积分，销售提升有什么建议？",
                    "advisor_channel": "auto",
                },
            ).json()
            now_ts = int(time.time())
            r2 = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": f"{fake_u}，销售提升有什么建议？",
                    "advisor_channel": "auto",
                    "prev_intent": r1["intent"],
                    "prev_scope": r1["query_scope"],
                    "prev_turn_ts": now_ts,
                },
            ).json()
            assert r2["query_scope"]["forbid_remote"] is True, (fake_u, r2["query_scope"])
            assert r2["query_scope"]["forbid_paid"] is True, (fake_u, r2["query_scope"])
            _reset_counts(counts)
            r3 = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": f"{real_other}，销售提升有什么建议？",
                    "advisor_channel": "auto",
                    "prev_intent": r2["intent"],
                    "prev_scope": r2["query_scope"],
                    "prev_turn_ts": now_ts,
                },
            ).json()
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), (fake_u, real_other, counts)
            assert r3["engine_mode"] == "deterministic"

        # 比较基准全族保持当前默认账期 2026-09-01 ~ 2026-10-01
        for cmp_q in (
            "较之上月，水岸超市销售如何",
            "相比之下上月，水岸超市销售如何",
            "同上月比较，水岸超市销售如何",
            "上月对比下来，水岸超市销售如何",
            "参照上月，水岸超市销售如何",
            "以上月为基准，水岸超市销售如何",
        ):
            r_cmp = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={"message": cmp_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert r_cmp["query_scope"]["period_start"] == "2026-09-01", (cmp_q, r_cmp)
            assert r_cmp["query_scope"]["period_end"] == "2026-10-01", (cmp_q, r_cmp)


def test_zk1_r6_unknown_product_financials_and_long_window_variants(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-06,07 + OPUS-R5-5：未知品自然财务问法零泄露与超 8 字新规格词熔断澄清。"""
    pwd = secrets.token_urlsafe(18)
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid_fin = f"t_zk1_r6_fin_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        _seed_s6_finance_ledger(db, tid_fin)
    with TestClient(
        create_app(local_identity=(tid_fin, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_fin:
        cli_fin.auth = ("boss", pwd)
        for q in (
            "玫瑰露赊账多少",
            "玫瑰露还有多少赊账",
            "玫瑰露的赊销额是多少",
            "玫瑰露有没有退过货",
            "玫瑰露有多少人欠款",
            "玫瑰露这个品欠了多少钱",
            "玫瑰露的赊欠金额是多少",
            "玫瑰露有没有出现过退货",
            "玫瑰露退过货么",
            "玫瑰露的账款是多少",
            "玫瑰露欠供应商多少钱",
        ):
            ai_advisor.reset_advisor_rate_limits()
            res = cli_fin.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert res["query_scope"] is None, (q, res)
            assert "未在当前账本中找到商品" in res["reply"], (q, res["reply"])
            for leak_tok in ("4,500", "3,000", "600.00", "100.00"):
                assert leak_tok not in res["reply"], (q, res["reply"])

    tid_p = f"t_zk1_r6_prod_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        seed_s2_products(db, tid_p)
    with TestClient(
        create_app(local_identity=(tid_p, "boss", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_p:
        cli_p.auth = ("boss", pwd)
        for vq in (
            "清润绿茶有没有适合送礼的精美礼盒装？",
            "清润绿茶有没有适合夏天喝的新包装版？",
            "清润绿茶有没有更实惠的家庭分享装？",
            "清润绿茶有没有专供餐饮渠道的大包装？",
        ):
            ai_advisor.reset_advisor_rate_limits()
            rv = cli_p.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": vq, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert rv["query_scope"] is None, (vq, rv)
            assert "2,222" not in rv["reply"], (vq, rv["reply"])


def test_zk1_r6_slot_negations_inflected_causes_and_closed_world_cache_subjects(
    app_engine, tmp_path: Path
) -> None:
    """R5-05,09,10 + OPUS-R5-3,6：双通道方向否定/屈折因果拒绝与缓存全形态封闭世界指标核对。"""
    tid = f"t_zk1_r6_ev_{uuid.uuid4().hex[:8]}"
    boss = ViewerContext(
        tenant_id=tid,
        user_id="boss-r6",
        role="boss",
        display_name="老板",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    cloud_advisor.write_tenant_byok_secret(tid, api_key="sk-r6-local", config_dir=tmp_path)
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
            rule_code="ZK-R6-001",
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
            job_token_hash="f" * 64,
            cloud_job_id=f"cj_r6_{uuid.uuid4().hex[:10]}",
            mode="expert",
            x25519_priv=x_priv,
            packet=pkt,
            local_fact_map=fmap,
            local_entity_map=emap,
            local_draft=draft,
            viewer_role="boss",
            principal_id="pri-r6",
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
    for bad_neg in (
        "水岸超市净销售不太可能下降 {{F1}}。",
        "水岸超市净销售下降了？不见得 {{F1}}。",
        "水岸超市净销售下降这说辞站不住 {{F1}}。",
        "水岸超市净销售下降根本站不住脚 {{F1}}。",
        "水岸超市净销售又有谁说不下降呢 {{F1}}。",
        "净销售下降纯属扯淡 {{F1}}。",
        "净销售下降纯属胡说 {{F1}}。",
        "净销售下降是无稽之谈 {{F1}}。",
        "净销售下降根本无从谈起 {{F1}}。",
        "净销售下降未必属实 {{F1}}。",
        "净销售下降谈何说起 {{F1}}。",
        "净销售下降？绝无此事 {{F1}}。",
        "净销售下降的说法未必成立 {{F1}}。",
    ):
        assert _run_dual(bad_neg) == ("deterministic", "deterministic"), bad_neg

    for bad_rc in (
        "暂无证据表明竞品促销反而整条街封了路。",
        "暂无证据表明竞品促销，隔壁修了路。",
        "暂无证据表明隔壁音乐节取消反而客流急剧枯竭。",
    ):
        assert _run_dual("水岸超市净销售环比下降 {{F1}}。", [bad_rc]) == (
            "deterministic",
            "deterministic",
        ), bad_rc

    # 缓存封闭世界指标归属核对（无“本期”、跨逗号、冒号及 16+ 费用指标全部拒绝借同额放行）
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
        assert cloud_advisor.store_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=boss.user_id,
            auth_method="session",
            data_scope_hash="dsh_r6_ok",
            waiver_flag=False,
            signal_hash="dsh_r6_ok",
            actual_tier="expert",
            cloud_content_epoch="ep_r6",
            data_import_epoch="imp_r6",
            response_obj=base_cache,
        )
        hit_ok = cloud_advisor.lookup_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=boss.user_id,
            auth_method="session",
            data_scope_hash="dsh_r6_ok",
            waiver_flag=False,
            signal_hash="dsh_r6_ok",
            requested_tier="expert",
            cloud_content_epoch="ep_r6",
            data_import_epoch="imp_r6",
        )
        assert hit_ok is not None
        assert hit_ok[0].engine_mode == "cloud_expert_verified"

        tampered_replies = [
            "水电费为 ¥300.00。",
            "水电费是 ¥300.00。",
            "水电费达 ¥300.00。",
            "水电费：¥300.00。",
            "水电费支出 ¥300.00。",
            "本期，水电费为 ¥300.00。",
            *(
                f"本期{m_name}：¥300.00。"
                for m_name in (
                    "广告费",
                    "营销费",
                    "招待费",
                    "差旅费",
                    "运输费",
                    "税金",
                    "商誉",
                    "保险费",
                    "咨询费",
                    "审计费",
                    "诉讼费",
                    "快递费",
                    "包装费",
                    "印刷费",
                    "通讯费",
                    "办公费",
                )
            ),
        ]
        for idx, bad_rep in enumerate(tampered_replies):
            dsh = f"dsh_r6_bad_{idx}"
            assert cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                actual_tier="expert",
                cloud_content_epoch="ep_r6",
                data_import_epoch="imp_r6",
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
                cloud_content_epoch="ep_r6",
                data_import_epoch="imp_r6",
            )
            assert hit is not None, (bad_rep, hit)
            assert hit[0].engine_mode == "deterministic", (bad_rep, hit[0])
