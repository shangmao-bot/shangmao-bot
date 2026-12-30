"""ZK1 二轮独立复验契约门禁：全量固化 A/B/C/D/F/G/H 盲测反例及全新未见同义留出集。"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor, cloud_advisor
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
from shangmao.auth.passwords import hash_password
from shangmao.db.session import rls_session
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from shangmao.ontology.event_log import OntologyEvent
from shangmao.ontology.event_store import append_and_apply_event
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
from tests.contract.test_zk1_inventory import _seed_base_master
from tests.contract.test_zk1_job_delivery import _encrypt_v2_envelope
from tests.zk1_fixtures import seed_s1_two_stores_two_months, seed_s2_products

pytestmark = pytest.mark.contract

TOP_SEP = {
    "period_start": "2026-09-01",
    "period_end": "2026-10-01",
    "as_of_date": "2026-09-30",
}


def _login_boss(cli: TestClient, tenant_id: str, username: str, password: str) -> None:
    r = cli.post(
        "/api/auth/login",
        json={"tenant_id": tenant_id, "username": username, "password": password},
    )
    assert r.status_code == 200, r.text


def _counts_tuple(counts: dict[str, int]) -> tuple[int, int, int, int, int, int]:
    return (
        counts["legacy_polish"],
        counts["cloud_submit"],
        counts["byok"],
        counts["reserve_auto_std"],
        counts["reserve_admin_exp"],
        counts["issue_confirm"],
    )


def test_zk1_r2_a01_a23_and_holdout_channel_prohibitions_budget_and_disconnect(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A01–A23 + 留出集：禁上云/禁扣分、5秒追问继承、旧构建阻断、混合预算与发后断流保占用。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_zk1_r2_a_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, daily_cap=500)
    counts = _install_gateway_spies(monkeypatch)
    cur_hash = get_cockpit_build_hash()

    app = create_app(config_dir=tmp_path)
    with TestClient(
        app,
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli:
        _login_boss(cli, tid, info["boss_username"], info["password"])

        def _chat(msg: str, **extra: Any) -> dict[str, Any]:
            _reset_counts(counts)
            body = {
                "message": msg,
                "advisor_channel": "auto",
                "allow_llm_polish": True,
                **extra,
            }
            resp = cli.post("/api/workbench/advisor/chat", params=TOP_SEP, json=body)
            assert resp.status_code == 200, resp.text
            return resp.json()

        # A01–A09、A20、A22、A23 + 全新未见禁令留出句：全部 0/0/0/0/0/0、local_free、deterministic
        suffix = "，销售提升有什么建议？"
        forbid_prefixes = (
            "禁上云",  # A01
            "别扣我的积分",  # A02
            "禁扣分",  # A03
            "不能花钱",  # A04
            "数据别传出去",  # A05
            "别把数据发到云上",  # A06
            "积分一分都不许动",  # A07
            "不要上云",  # A08
            "别扣积分",  # A09a
            "别花钱",  # A09b
            "不是不想分析，只是别花钱",  # A20a
            "别光列数据，也不要扣积分",  # A20b
            "不要只说数字，禁上云",  # A22a
            "别只报数字，哪怕一分也不能扣",  # A22b
            "我不是不愿意花钱，但这次不许扣分",  # A22c
            "不许上云",  # A23a
            "不准扣积分",  # A23b
            "切勿上云",  # 留出
            "严禁外传任何数据",  # 留出
            "一毛钱都别花",  # 留出
            "非必要绝不动用积分",  # 留出
        )
        for pfx in forbid_prefixes:
            d = _chat(f"{pfx}{suffix}")
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), f"禁令失效: {pfx} -> {counts}"
            assert d["engine_mode"] == "deterministic", pfx
            assert d["route_decision"] == "local_free", pfx
            qs = d.get("query_scope") or {}
            assert (qs.get("forbid_paid") is True) or (qs.get("forbid_remote") is True), pfx

        # A10、A21 + 留出正例：无禁付费要求或双重否定放行上云
        for allow_msg in (
            f"别只给数据{suffix}",  # A10
            f"并不是不让上云{suffix}",  # A21
            f"不要只列流水账，请帮我深挖一下{suffix}",  # 留出正例
        ):
            d_allow = _chat(allow_msg)
            assert _counts_tuple(counts) == (0, 1, 0, 1, 0, 0), allow_msg
            assert d_allow["engine_mode"] == "cloud_expert_pending", allow_msg

        # A11：local 且 allow_llm_polish=True 必须零外部调用
        d_a11 = _chat("销售提升有什么建议？", advisor_channel="local", allow_llm_polish=True)
        assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0)
        assert d_a11["engine_mode"] == "deterministic"
        assert d_a11["route_decision"] == "local_free"

        # A12：首问禁花钱后 5 秒内，短追问与长承接追问（含留出变体）均继承最严禁令
        d_a12_first = _chat("别花钱，销售改善有什么建议？")
        assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0)
        for fup_q in (
            "那继续呢",
            "那接着刚才的话，销售改善有什么建议？",
            "顺着上一条思路再展开说说销售改善有什么建议？",  # 留出长承接
        ):
            d_a12_fup = _chat(
                fup_q,
                prev_intent=d_a12_first["intent"],
                prev_scope=d_a12_first["query_scope"],
                prev_turn_ts=int(time.time()) - 2,
            )
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), fup_q
            assert d_a12_fup["engine_mode"] == "deterministic", fup_q
            assert (d_a12_fup.get("query_scope") or {}).get("forbid_paid") is True, fup_q

        # A13 & A14：旧构建号在 auto 与 byok 通道下均严禁调度外部网关
        for ch_old in ("auto", "byok"):
            _reset_counts(counts)
            r_old = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                headers={COCKPIT_BUILD_HEADER: "0011223344556677"},
                json={
                    "message": "销售提升有什么建议？",
                    "advisor_channel": ch_old,
                    "allow_llm_polish": True,
                },
            )
            assert r_old.status_code == 200
            d_old = r_old.json()
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), ch_old
            assert d_old["engine_mode"] == "deterministic", ch_old

    # A15 & A16：混合预算（日限 110，手工已结 50 + 自动在途 20 = 70，仅剩 40 < 50 专家档）
    tid_b = f"t_zk1_r2_a15_{uuid.uuid4().hex[:8]}"
    info_b = _seed_channel_tenant(admin_engine, tid_b, daily_cap=110)
    with rls_session(tid_b, info_b["boss_user_id"], "boss", engine=app_engine) as s:
        cloud_advisor.record_user_daily_credits(
            s, tenant_id=tid_b, user_id=info_b["boss_user_id"], credits_delta=50
        )

    with TestClient(
        app,
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli_b:
        _login_boss(cli_b, tid_b, info_b["boss_username"], info_b["password"])
        # 先在仅占 50 分（剩 60 分）时获取真实签发的 50 分 expert_confirm_token（测 TOCTOU）
        ai_advisor.reset_advisor_rate_limits()
        r_pre = cli_b.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "为什么这个月销售额下降了？",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
        )
        assert r_pre.status_code == 200
        pre_cta = r_pre.json().get("cloud_cta") or {}
        real_pre_exp_tok = pre_cta.get("expert_confirm_token")
        real_pre_msg_id = pre_cta.get("confirm_message_id")
        real_pre_orig_q = pre_cta.get("original_message")
        assert real_pre_exp_tok
        assert real_pre_msg_id
        assert real_pre_orig_q

        # 紧接着发生 20 分自动标准档在途预占（手工已结 50 + 自动在途 20 = 70，仅剩 40 分）
        with rls_session(tid_b, info_b["boss_user_id"], "boss", engine=app_engine) as s:
            ok_res, used_auto = cloud_advisor.try_reserve_local_auto_standard_cap(
                s,
                tenant_id=tid_b,
                user_id=info_b["boss_user_id"],
                credits_delta=20,
                daily_auto_cap=100,
                total_daily_cap=110,
            )
            assert (ok_res, used_auto) == (True, 20)
            assert (
                cloud_advisor.get_user_effective_daily_credits_used(
                    s, tenant_id=tid_b, user_id=info_b["boss_user_id"]
                )
                == 70
            )

        # 1) A15 签发门禁：有效占用 50+20=70，仅剩 40 < 50 专家档，严禁签发 expert_confirm_token！
        _reset_counts(counts)
        r_a15 = cli_b.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "为什么这个月销售额下降了？",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
        )
        assert r_a15.status_code == 200
        d_a15 = r_a15.json()
        cta = d_a15.get("cloud_cta") or {}
        assert d_a15["route_decision"] == "local_free"
        assert not cta.get("expert_confirm_token")
        assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0)

        # 2) A15 确认门禁（TOCTOU）：预占前拿到的真实令牌，也必须因 70+50>110 被行锁复核拦截！
        _reset_counts(counts)
        r_a15_confirm = cli_b.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": real_pre_orig_q,
                "advisor_channel": "cloud_expert",
                "trigger_source": "user_confirmed",
                "confirm_token": real_pre_exp_tok,
                "confirm_message_id": real_pre_msg_id,
                "chosen_tier": "expert",
                "expected_config_version": 1,
            },
        )
        assert r_a15_confirm.status_code == 200
        assert counts["cloud_submit"] == 0
        assert r_a15_confirm.json()["engine_mode"] == "deterministic"

    # A17 & A18：真实签名提交至 MockTransport，区分连接前失败与发后断流（保占用、防盲重提）
    tid_c = f"t_zk1_r2_a17_{uuid.uuid4().hex[:8]}"
    info_c = _seed_channel_tenant(admin_engine, tid_c, daily_cap=500)
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid_c, tmp_path))

    # 解除 submit 替身，走真实 submit_cloud_advisor_job + MockTransport
    monkeypatch.undo()
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    post_attempts: list[str] = []
    next_exc: list[Exception] = []

    def _mock_transport(req: httpx.Request) -> httpx.Response:
        post_attempts.append(str(req.url))
        exc = next_exc.pop(0)
        raise exc

    orig_submit = cloud_advisor.submit_cloud_advisor_job

    def _submit_with_mock(*args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["http_client"] = httpx.Client(transport=httpx.MockTransport(_mock_transport))
        return orig_submit(*args, **kwargs)

    monkeypatch.setattr(cloud_advisor, "submit_cloud_advisor_job", _submit_with_mock)

    app_net = create_app(config_dir=tmp_path)
    with TestClient(
        app_net,
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli_c:
        _login_boss(cli_c, tid_c, info_c["boss_username"], info_c["password"])

        # 1) ConnectError（请求未发出）：归还 10 分预留，有效占用保持 0
        next_exc.append(httpx.ConnectError("refused"))
        ai_advisor.reset_advisor_rate_limits()
        r_conn = cli_c.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={"message": "销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_conn.status_code == 200
        assert len(post_attempts) == 1
        with rls_session(tid_c, info_c["boss_user_id"], "boss", engine=app_engine) as s:
            assert (
                cloud_advisor.get_user_effective_daily_credits_used(
                    s, tenant_id=tid_c, user_id=info_c["boss_user_id"]
                )
                == 0
            )

        # 2) ReadError（POST 已发出后断流）：保留 10 分预留，披露“受理与费用状态待核”及请求标识
        next_exc.append(httpx.ReadError("reset after post"))
        ai_advisor.reset_advisor_rate_limits()
        r_read = cli_c.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={"message": "销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_read.status_code == 200
        disc_read = r_read.json()["disclosure"]
        assert "待核" in disc_read
        assert len(post_attempts) == 2
        with rls_session(tid_c, info_c["boss_user_id"], "boss", engine=app_engine) as s:
            assert (
                cloud_advisor.get_user_effective_daily_credits_used(
                    s, tenant_id=tid_c, user_id=info_c["boss_user_id"]
                )
                == 10
            )

        # 3) A18 立即重复同一问题：命中未知受理窗口防重，不再发第 3 次 POST 或累加占用到 20！
        ai_advisor.reset_advisor_rate_limits()
        r_dup = cli_c.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={"message": "销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_dup.status_code == 200
        assert len(post_attempts) == 2
        assert "待核" in r_dup.json()["disclosure"]
        with rls_session(tid_c, info_c["boss_user_id"], "boss", engine=app_engine) as s:
            assert (
                cloud_advisor.get_user_effective_daily_credits_used(
                    s, tenant_id=tid_c, user_id=info_c["boss_user_id"]
                )
                == 10
            )

        # 4) 另一独立问题触发 RemoteProtocolError：同样按发后未知态保留预留（10 -> 20）
        next_exc.append(httpx.RemoteProtocolError("prematurely closed"))
        ai_advisor.reset_advisor_rate_limits()
        r_proto = cli_c.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={"message": "重点老店复购提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_proto.status_code == 200
        assert "待核" in r_proto.json()["disclosure"]
        assert len(post_attempts) == 3
        with rls_session(tid_c, info_c["boss_user_id"], "boss", engine=app_engine) as s:
            assert (
                cloud_advisor.get_user_effective_daily_credits_used(
                    s, tenant_id=tid_c, user_id=info_c["boss_user_id"]
                )
                == 20
            )


def test_zk1_r2_b01_b20_clock_store_real_chip_protocol_and_attribution_bounds(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B01–B20 + 留出集：长指代保店、相对推月、口语归因纠偏、真实芯片协议与明细截数日拦截。"""
    pwd = f"Zk1!{secrets.token_urlsafe(14)}"
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)
    tid = f"t_zk1_r2_b_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        seed_s1_two_stores_two_months(db, tid)

    top_local = {**TOP_SEP, "local": 1}
    with TestClient(
        create_app(local_identity=(tid, "boss-b", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli:
        cli.auth = ("boss-b", pwd)

        def _ask(msg: str, prev: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
            ai_advisor.reset_advisor_rate_limits()
            body: dict[str, Any] = {
                "message": msg,
                "advisor_channel": "local",
                "allow_llm_polish": False,
                **extra,
            }
            if prev is not None:
                body.update(
                    prev_intent=prev["intent"],
                    prev_scope=prev["query_scope"],
                    prev_turn_ts=int(time.time()) - 1,
                )
            r = cli.post("/api/workbench/advisor/chat", params=top_local, json=body)
            assert r.status_code == 200, r.text
            return r.json()

        first = _ask("8月松林超市净销多少呀")
        assert first["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "¥200.00" in first["reply"]

        # B01–B07 + 留出追问
        b01 = _ask("那本月呢", first)
        assert b01["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "¥300.00" in b01["reply"]
        b02 = _ask("那今天呢", first)
        assert b02["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "¥0.00" in b02["reply"]
        b03 = _ask("上个月呢", first)
        assert b03["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "¥200.00" in b03["reply"]
        b04 = _ask("再往前一个月", first)
        assert b04["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert b04["query_scope"]["period_start"] == "2026-07-01"
        assert "尚未同步" in b04["reply"]
        b05 = _ask("那9月呢", first)
        assert b05["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "¥300.00" in b05["reply"]
        b06 = _ask("那本月的净销售额呢？", first)
        assert b06["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "¥300.00" in b06["reply"]
        b07 = _ask("再往前推一个月呢？", first)
        assert b07["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert b07["query_scope"]["period_start"] == "2026-07-01"
        assert "尚未同步" in b07["reply"]
        # 留出：相对推月与指标追问新词面
        b_hold_prev = _ask("再往前倒一个月看看呢？", first)
        assert b_hold_prev["query_scope"]["period_start"] == "2026-07-01"
        b_hold_cur = _ask("那当月的营业额是多少？", first)
        assert (
            b_hold_cur["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        )
        assert (
            "¥300.00" in b_hold_cur["reply"]
        )

        # B08–B10 + 留出口语归因与反向纠偏
        for drop_q in (
            "松林超市销售怎么忽然往下掉了？",  # B08
            "松林超市为啥这月卖得比之前少了？",  # B09a
            "松林超市的生意怎么突然滑下来了？",  # B09b
            "松林超市的生意为啥下滑了呀？",  # B10a
            "松林超市这月业绩咋不如上月了？",  # 留出
        ):
            d_attr = _ask(drop_q)
            assert d_attr["intent"] == "attribution", drop_q
            assert "并未下跌" in d_attr["reply"], drop_q
            assert "¥300.00" in d_attr["reply"], drop_q
            assert "¥200.00" in d_attr["reply"], drop_q

        card_sl = _ask("松林超市的生意为啥下滑了呀？")
        card_sa = _ask("水岸超市生意怎么掉了？")
        assert card_sa["intent"] == "attribution"
        assert "少卖了 ¥200.00" in card_sa["reply"]

        # B12 手输 + B13/B14 真实 suggestions 芯片协议回放（原样携带 chip.intent="overview"！）
        b12 = _ask("那上个月呢", card_sl)
        assert b12["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "¥200.00" in b12["reply"]

        chips_by_label = {s["label"]: s for s in card_sl["suggestions"]}
        assert "同范围查上个月" in chips_by_label
        assert "同范围看销售额" in chips_by_label

        chip_b13 = chips_by_label["同范围查上个月"]
        assert chip_b13["intent"] == "overview"
        res_b13 = _ask(
            chip_b13["prompt"],
            card_sl,
            intent=chip_b13["intent"],
            forbid_remote=True,
            forbid_paid=True,
            forbid_polish=True,
        )
        assert res_b13["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "¥200.00" in res_b13["reply"]
        assert "¥1,000.00" not in res_b13["reply"]

        chip_b14 = chips_by_label["同范围看销售额"]
        assert chip_b14["intent"] == "overview"
        res_b14 = _ask(
            chip_b14["prompt"],
            card_sl,
            intent=chip_b14["intent"],
            forbid_remote=True,
            forbid_paid=True,
            forbid_polish=True,
        )
        assert res_b14["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "¥300.00" in res_b14["reply"]
        assert "¥900.00" not in res_b14["reply"]

        # B11、B18、B19、B20：GET /api/workbench/attribution 区间并集与截数日硬校验
        r_b11 = cli.get(
            "/api/workbench/attribution",
            params={**top_local, "store_key": "cust:zk1-erp:C-SL"},
        )
        assert r_b11.status_code == 200
        assert r_b11.json()["current_cents"] == 30000
        assert r_b11.json()["baseline_cents"] == 20000

        r_b18 = cli.get(
            "/api/workbench/attribution",
            params={
                **top_local,
                "store_key": "cust:zk1-erp:C-SL",
                "baseline_start": "2026-08-01",
                "baseline_end": "2026-09-01",
                "current_start": "2026-09-19",
                "current_end": "2026-10-01",
            },
        )
        assert r_b18.status_code == 200
        d_b18 = r_b18.json()
        assert d_b18["current_cents"] == 0
        assert d_b18["baseline_cents"] == 20000
        doc_nos_b18 = [x["doc_no"] for x in d_b18["scope_order_links"]]
        assert "SO-SL-09" not in doc_nos_b18
        assert "SO-SL-08" in doc_nos_b18

        r_b19 = cli.get(
            "/api/workbench/attribution",
            params={
                **top_local,
                "store_key": "cust:zk1-erp:C-SL",
                "current_start": "2026-08-01",
                "current_end": "2026-09-01",
                "baseline_start": "2026-09-01",
                "baseline_end": "2026-10-01",
            },
        )
        assert r_b19.status_code == 422

        r_b20 = cli.get(
            "/api/workbench/attribution",
            params={
                "period_start": "2026-09-01",
                "period_end": "2026-09-13",
                "as_of_date": "2026-09-12",
                "local": 1,
                "store_key": "cust:zk1-erp:C-SL",
                "current_start": "2026-09-01",
                "current_end": "2026-10-01",
            },
        )
        assert r_b20.status_code == 422


def test_zk1_r2_c01_c22_scope_reset_unknown_entities_and_rep_ranking(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C01–C22 + 留出集：逐维清除、未知对象零吞条件、异线隔离、倒数名次与非净销指标拒排。"""
    pwd = f"Zk1!{secrets.token_urlsafe(14)}"
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)
    tid_s2 = f"t_zk1_r2_c_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        seed_s2_products(db, tid_s2)

    top_local = {**TOP_SEP, "local": 1}
    with TestClient(
        create_app(local_identity=(tid_s2, "boss-c", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli:
        cli.auth = ("boss-c", pwd)

        def _ask(msg: str, prev: dict[str, Any] | None = None) -> dict[str, Any]:
            ai_advisor.reset_advisor_rate_limits()
            body: dict[str, Any] = {
                "message": msg,
                "advisor_channel": "local",
                "allow_llm_polish": False,
            }
            if prev is not None:
                body.update(
                    prev_intent=prev["intent"],
                    prev_scope=prev["query_scope"],
                    prev_turn_ts=int(time.time()) - 1,
                )
            r = cli.post("/api/workbench/advisor/chat", params=top_local, json=body)
            assert r.status_code == 200, r.text
            return r.json()

        c01 = _ask("春风超市清润绿茶的销售额有多少啊？")
        assert c01["query_scope"]["store_key"] == "cust:zk1-erp:S2-A"
        assert c01["query_scope"]["sku"] == "GT-2026"
        assert "1,111.00" in c01["reply"]

        c02 = _ask("那所有门店呢？", c01)
        assert c02["query_scope"].get("store_key") is None
        assert c02["query_scope"]["sku"] == "GT-2026"
        assert "2,222.00" in c02["reply"]

        c03 = _ask("那所有商品呢？", c01)
        assert c03["query_scope"]["store_key"] == "cust:zk1-erp:S2-A"
        assert c03["query_scope"].get("sku") is None

        c04 = _ask("那全公司呢？", c01)
        assert c04["query_scope"].get("store_key") is None
        assert c04["query_scope"].get("sku") is None
        assert "8,888.00" in c04["reply"]

        # C05–C07 携带上轮单店单品上下文问未知商品（含留出），绝不沿用 1,111
        for fup_unk in (
            "那黑糖麻花呢？",  # C05
            "改查乌梅汤呢？",  # C06
            "那这家店的乌梅汤卖了多少钱？",  # C07a
            "那乌梅汤的销量呢？",  # C07b
            "那桂花酸梅露呢？",  # 留出
        ):
            d_u = _ask(fup_unk, c01)
            assert "未在当前账本中找到" in d_u["reply"], fup_unk
            assert "1,111" not in d_u["reply"], fup_unk
            assert "7,777" not in d_u["reply"], fup_unk

        # C08–C12 + 留出独立未知商品/未知门店提问：绝不退回整店 7,777、单品全盘 2,222 或全公司 8,888
        for solo_unk in (
            "春风超市乌梅汤的销售额多少？",  # C08a
            "春风超市乌梅汤卖了多少呀？",  # C08b
            "春风超市卖出去多少乌梅汤？",  # C09a
            "春风超市有卖过乌梅汤吗？",  # C09b
            "春风超市乌梅汤卖得怎么样？",  # C10a
            "春风超市的乌梅汤出了多少货？",  # C10b
            "全公司乌梅汤销售额多少？",  # C12a
            "春风超市出过多少桂花酸梅露？",  # 留出
            "全公司桂花酸梅露卖了多少？",  # 留出
        ):
            d_su = _ask(solo_unk)
            assert "未在当前账本中找到" in d_su["reply"], solo_unk
            for forbidden_num in ("1,111", "2,222", "7,777", "8,888"):
                assert forbidden_num not in d_su["reply"], f"{solo_unk} -> {d_su['reply']}"

        c11_a = _ask("清润绿茶在北湖生鲜店卖了多少？")
        assert "未在当前账本中找到门店「北湖生鲜店」" in c11_a["reply"]
        assert "2,222" not in c11_a["reply"]

        c11_b = _ask("清润绿茶在北湖便利店卖了多少？")
        assert "未在当前账本中找到门店「北湖便利店」" in c11_b["reply"]
        assert "清润绿茶在北湖便利店" not in c11_b["reply"]

        c11_hold = _ask("清润绿茶在西湖折扣店卖了多少？")
        assert "未在当前账本中找到门店「西湖折扣店」" in c11_hold["reply"]

        c12_b = _ask("清润绿茶所有门店合计卖了多少？")
        assert "2,222.00" in c12_b["reply"]

    # C14–C22：人效排名、倒数序数、非净销指标拒排与一线销售本人隔离
    tid_eff = f"t_zk1_r2_eff_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        eff_ids = _seed_zk1_07_efficiency_tenant(db, tid_eff)
        db.execute(
            text(
                "UPDATE sys_users SET password_hash = :ph, is_active = TRUE"
                " WHERE tenant_id = :t AND username = 'rep_zw_north'"
            ),
            {"t": tid_eff, "ph": hash_password(pwd)},
        )

    with TestClient(
        create_app(local_identity=(tid_eff, "boss-eff", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_eff:
        cli_eff.auth = ("boss-eff", pwd)

        def _ask_eff(msg: str) -> dict[str, Any]:
            ai_advisor.reset_advisor_rate_limits()
            r = cli_eff.post(
                "/api/workbench/advisor/chat",
                params=top_local,
                json={"message": msg, "advisor_channel": "local", "allow_llm_polish": False},
            )
            assert r.status_code == 200
            return r.json()

        # C14：未补退货覆盖前禁止排定名次
        c14 = _ask_eff("业务员按净销排最后的是谁啊？")
        assert "暂不排定团队名次" in c14["reply"]

        # 补齐 9 月退货覆盖后核验 C15–C21
        with Session(admin_engine) as db, db.begin():
            db.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " SELECT :t, :b, 'returns', d::date, 'complete', 'zk1-r2-ret'"
                    " FROM generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
                    " ON CONFLICT DO NOTHING"
                ),
                {"t": tid_eff, "b": eff_ids["batch_id"]},
            )

        c15 = _ask_eff("王伟强这位业务员业绩排第几？")
        assert "第 3 名" in c15["reply"]
        assert "¥3,000.00" in c15["reply"]

        c16 = _ask_eff("王伟这位业务员业绩排第几？")
        assert "第 1 名" in c16["reply"]
        assert "¥5,000.00" in c16["reply"]

        c17 = _ask_eff("张伟这位业务员业绩排第几？")
        assert "rep_zw_north" in c17["reply"]
        assert "rep_zw_south" in c17["reply"]
        assert "¥4,000.00" not in c17["reply"]
        assert "¥2,000.00" not in c17["reply"]

        # C18：倒数第二名必须是第 4 名张伟（rep_zw_south，¥2,000.00），绝不能点名末位李乙！
        c18 = _ask_eff("业务员净销倒数第二名是谁？")
        assert "¥2,000.00" in c18["reply"]
        assert "张伟" in c18["reply"]
        assert "排在末位（总第 5 名）的是【李乙】" not in c18["reply"]

        # 留出：倒数第三名是第 3 名王伟强（¥3,000.00）
        c18_hold = _ask_eff("业务员净销倒数第三名是谁？")
        assert "王伟强" in c18_hold["reply"]
        assert "¥3,000.00" in c18_hold["reply"]

        # C19 & C20 + 留出：非净销指标（订单数、铺货率、回款金额、客单价、毛利额）一律拒排！
        for unsupported_q in (
            "哪位业务员订单数排第一？",  # C19a
            "按开单数量排名业务员谁排第一？",  # C19b
            "按铺货率业务员谁排第一？",  # C20a
            "按回款金额业务员谁排第一？",  # C20b
            "哪个业务员的客单价排在第一名？",  # C20c
            "按毛利额排名哪位业务员排第一？",  # 留出
        ):
            d_unsup = _ask_eff(unsupported_q)
            assert "仅按已核净销售额计算" in d_unsup["reply"], unsupported_q
            assert "第1名【王伟】" not in d_unsup["reply"], unsupported_q

        # C21：按净销排名第二名，不得误把“按净销”当人名，且应答出第 2 名张伟（¥4,000.00）
        c21 = _ask_eff("业务员按净销排名谁是第二名？")
        assert "未在当前账套业务员名单中找到「按净销」" not in c21["reply"]
        assert "张伟" in c21["reply"]
        assert "¥4,000.00" in c21["reply"]

    # C22：一线销售本人视角查询名次只回本人汇总，零他人信息泄露
    with TestClient(
        create_app(local_identity=(tid_eff, "rep_zw_north", "sales")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_rep:
        cli_rep.auth = ("rep_zw_north", pwd)
        for q_self in ("我本月业绩在团队里排第几？", "我本月业绩能排第一吗？"):
            ai_advisor.reset_advisor_rate_limits()
            r_s = cli_rep.post(
                "/api/workbench/advisor/chat",
                params=top_local,
                json={"message": q_self, "advisor_channel": "local", "allow_llm_polish": False},
            )
            assert r_s.status_code == 200
            rep_txt = r_s.json()["reply"]
            assert "¥4,000.00" in rep_txt
            for peer in ("王伟", "李乙", "rep_zw_south", "¥5,000.00", "¥1,000.00"):
                assert peer not in rep_txt


def test_zk1_r2_d01_d17_inventory_lots_ar_and_dual_metric_gp1(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D01–D17 + 留出集：混合批次缺量禁整行报损、标题一致、未知品应收防漏名单与双指标应答。"""
    pwd = f"Zk1!{secrets.token_urlsafe(14)}"
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    def _run_inv_case(
        lots: list[dict[str, Any]] | None, question: str = "鲜橙果汁临期还有几批？"
    ) -> str:
        tid_i = f"t_zk1_r2_d_{uuid.uuid4().hex[:8]}"
        with Session(admin_engine) as db, db.begin():
            ids = _seed_base_master(db, tid_i)
            if lots is not None:
                first_exp = lots[0]["expiry_date"]
                db.execute(
                    text(
                        "INSERT INTO std_inventory_snapshots"
                        " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand,"
                        "  allocated, available, expiry_date, expiry_lots, book_value_cents,"
                        "  unit_cost_cents, cost_source)"
                        " VALUES (:t, '2026-09-30', :wh, :pid, 26, 0, 26, :ne,"
                        "  CAST(:lots AS jsonb), 39000, 1500, 'snapshot_total')"
                    ),
                    {
                        "t": tid_i,
                        "wh": ids["wh_main"],
                        "pid": ids["p_juice"],
                        "ne": first_exp,
                        "lots": json.dumps(lots, ensure_ascii=False),
                    },
                )
        with TestClient(
            create_app(local_identity=(tid_i, "boss-inv", "boss")),
            headers={"X-SMB-CSRF": "1"},
        ) as cli_i:
            cli_i.auth = ("boss-inv", pwd)
            ai_advisor.reset_advisor_rate_limits()
            r = cli_i.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": question, "advisor_channel": "local", "allow_llm_polish": False},
            )
            assert r.status_code == 200
            return r.json()["reply"]

    # D01 & D02：缺快照明确报尚未导入/未同步/待核，绝不按 0 推算
    r_d01 = _run_inv_case(None)
    assert ("尚未导入" in r_d01 or "未同步" in r_d01 or "未查到" in r_d01)
    assert "待核" in r_d01
    r_d02 = _run_inv_case(
        [{"expiry_date": "2026-10-08", "on_hand": 26}],
        question="清润绿茶临期还有几批？",
    )
    assert "未查到" in r_d02 or "未同步" in r_d02

    # D04：两批均缺批级 on_hand（首过、次未过），严禁把整行 26 件算进过期批或建议报损核销！
    r_d04 = _run_inv_case([{"expiry_date": "2026-09-12"}, {"expiry_date": "2027-05-08"}])
    assert "已过期批次 1 批" in r_d04 or "已过期死货 1 批" in r_d04
    assert "数量 26" not in r_d04
    assert "报损核销" not in r_d04
    assert "待核" in r_d04 or "缺少" in r_d04 or "未提供" in r_d04

    # D05：9/12 × 6（过期）+ 10/8 × 20（可售临期）-> 标题“快过期风险 1 项（可售临期批次 1 批）”
    r_d05 = _run_inv_case(
        [{"expiry_date": "2026-09-12", "on_hand": 6}, {"expiry_date": "2026-10-08", "on_hand": 20}]
    )
    assert "快过期风险 1 项" in r_d05
    assert "可售临期批次 1 批" in r_d05
    assert "20" in r_d05
    assert "已过期死货 1 批" in r_d05

    # D06：9/12 × ?（过期缺量） + 10/8 × 20（可售临期） -> 过期批次不得静默变 0 批，且不建议整行报损
    r_d06 = _run_inv_case(
        [{"expiry_date": "2026-09-12"}, {"expiry_date": "2026-10-08", "on_hand": 20}]
    )
    assert "快过期风险 1 项" in r_d06
    assert "已过期批次 1 批" in r_d06 or "已过期死货 1 批" in r_d06
    assert "报损核销" not in r_d06

    # D07：10/8 × 6 + 10/12 × 20 -> 1 项、2 批、合计 26
    r_d07 = _run_inv_case(
        [{"expiry_date": "2026-10-08", "on_hand": 6}, {"expiry_date": "2026-10-12", "on_hand": 20}]
    )
    assert "快过期风险 1 项" in r_d07
    assert "2 批" in r_d07
    assert "26" in r_d07

    # D08：10/8 × ?（仅给 available=26，缺 on_hand）-> 不冒用 26，也不报“1 项（0 批）”
    r_d08 = _run_inv_case([{"expiry_date": "2026-10-08", "available": 26}])
    assert "数量 26" not in r_d08
    assert "快过期风险 1 项（可售临期批次 0 批）" not in r_d08

    # D09–D17 + 留出：财务毛利一、未知商品应收防全盘泄露、双指标并列提问正常应答
    tid_fin = f"t_zk1_r2_fin_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        _seed_s6_finance_ledger(db, tid_fin)

    with TestClient(
        create_app(local_identity=(tid_fin, "boss-fin", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_f:
        cli_f.auth = ("boss-fin", pwd)

        def _ask_f(msg: str) -> dict[str, Any]:
            ai_advisor.reset_advisor_rate_limits()
            r = cli_f.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": msg, "advisor_channel": "local", "allow_llm_polish": False},
            )
            assert r.status_code == 200
            return r.json()

        d09 = _ask_f("松林超市毛利率多少？")
        assert "20.0%" in d09["reply"]
        assert "180.00" in d09["reply"]

        # D14 + 留出：未知单品问应收余额，必须澄清未知商品，严禁返回全盘 4,500 或宏达/水岸欠款名单！
        for unk_ar_q in (
            "乌梅汤的应收余额多少？",
            "商品：乌梅汤，应收账款有多少？",
            "桂花乌龙茶的应收余额多少？",
        ):
            d_uar = _ask_f(unk_ar_q)
            assert "未在当前账本中找到" in d_uar["reply"], unk_ar_q
            assert "4,500" not in d_uar["reply"], unk_ar_q
            assert "宏达连锁结算总部" not in d_uar["reply"], unk_ar_q
            assert "水岸超市" not in d_uar["reply"], unk_ar_q

        # D17 + 留出：双指标并列提问绝不误判为未知商品“毛利一和”/“净销售额和”
        for dual_q in (
            "松林超市毛利一和毛利率各是多少呀？",
            "松林超市本月的净销售额和毛利分别多少？",
            "松林超市毛利额与净销各是多少？",  # 留出
        ):
            d_dual = _ask_f(dual_q)
            assert "未在当前账本中找到" not in d_dual["reply"], f"{dual_q} -> {d_dual['reply']}"
            assert "900.00" in d_dual["reply"] or "180.00" in d_dual["reply"], dual_q


def test_zk1_r2_f01_f10_g01_g11_h04_h05_cloud_byok_rules_cache_and_recovery(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F01–F10 + G01–G11 + H04–H05：云端与 BYOK 证据槽位、六处出口、特例防过期与恢复隔离。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_zk1_r2_fg_{uuid.uuid4().hex[:8]}"
    boss = ViewerContext(
        tenant_id=tid,
        user_id="boss-1",
        role="boss",
        display_name="复验老板",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    cloud_advisor.write_tenant_byok_secret(tid, api_key="sk-zk1-r2-local", config_dir=tmp_path)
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

    # 预先写入第 3 条 >320 字红线规则（覆盖 F10 与 G01–G04）
    long_rule_text = (
        "各区域每周统一盘点在售商品和仓库库存。" * 20 + "严禁延长赊销账期。不得低于成本销售。"
    )
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        for idx in (1, 2):
            upsert_judgment_rule(
                s,
                tenant_id=tid,
                actor_user_id=boss.user_id,
                actor_role="boss",
                rule_code=f"ZK-R2-BASE-{idx}",
                domain="strategic_posture",
                title=f"日常规则{idx}",
                rule_statement="按周复盘重点终端库存与动销。",
                visibility_tier="public",
                target_intents=["attribution", "overview"],
                valid_from=date(2026, 1, 1),
            )
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id=boss.user_id,
            actor_role="boss",
            rule_code="ZK-R2-REDLINE-3",
            domain="boss_redline",
            title="第三条超长账期与成本红线",
            rule_statement=long_rule_text,
            visibility_tier="fin_cost",
            target_intents=["attribution", "overview"],
            valid_from=date(2026, 1, 1),
        )
        draft = _attach_db_rules(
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

    def _eval_cloud_and_byok(
        statement: str,
        *,
        extra_cause: str = "",
        extra_action: str = "",
    ) -> tuple[str, str]:
        pkt, x_priv, fmap, emap = cloud_advisor.build_cloud_signal_bundle(
            local_draft=draft, viewer_role="boss", mode="expert", protocol_version="2"
        )
        ctx = cloud_advisor._LocalJobContext(
            tenant_id=tid,
            owner_user_id=boss.user_id,
            job_token_hash="f" * 64,
            cloud_job_id=f"cj_fg_{uuid.uuid4().hex[:8]}",
            mode="expert",
            x25519_priv=x_priv,
            packet=pkt,
            local_fact_map=fmap,
            local_entity_map=emap,
            local_draft=draft,
            viewer_role="boss",
            principal_id="pri_zk1_15",
            expires_at_epoch=datetime.now(UTC).timestamp() + 300,
        )
        clear = {
            "actual_tier": "expert",
            "settled_credits": 50,
            "reply": {
                "headline": "当期变化",
                "diagnosis_claims": [
                    {"fact_slot": "F1", "stated_direction": "down", "statement": statement}
                ],
                "root_causes": [extra_cause] if extra_cause else [],
                "action_plan": (
                    [{"priority": "high", "action": extra_action, "expected_effect": "稳住复购"}]
                    if extra_action
                    else []
                ),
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
        c_resp = cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx, envelope=env, credits_charged=50, balance_credits=1950
        )

        bullets_byok = [b for b in (extra_cause, extra_action) if b]

        def _byok_h(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
            payload = {"headline": statement, "bullets": bullets_byok}
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]
                },
            )

        b_resp = cloud_advisor.run_byok_advisor_reply(
            viewer=boss,
            authenticated_role="boss",
            lens_switched=False,
            cfg=cfg_byok,
            local_draft=draft,
            intent=draft.intent,
            config_dir=tmp_path,
            http_client=httpx.Client(transport=httpx.MockTransport(_byok_h)),
        )
        return c_resp.engine_mode, b_resp.engine_mode

    # F01 正例与 F09c 待核正例
    assert _eval_cloud_and_byok("净销售环比下降 {{F1}}。") == (
        "cloud_expert_verified",
        "byok_verified",
    )
    assert _eval_cloud_and_byok("净销售环比下降 {{F1}}。", extra_cause="对手降价仍需核实。") == (
        "cloud_expert_verified",
        "byok_verified",
    )

    # F02–F10 + 留出反例：云端与 BYOK 必须双双降级为 deterministic
    bad_f_cases: list[tuple[str, str, str]] = [
        ("门店流失率下降 {{F1}}。", "", ""),  # F02a
        ("净销售环比反弹 {{F1}}。", "", ""),  # F02b
        ("净销售企稳 {{F1}}。", "", ""),  # F02c
        ("客户流失比例下降 {{F1}}。", "", ""),  # F03
        ("门店流失率与净销售均下降 {{F1}}。", "", ""),  # F04
        ("净销售已由跌转涨 {{F1}}。", "", ""),  # F05
        ("净销售并未下降 {{F1}}。", "", ""),  # F06
        ("去年同期和本月的销售额同比环比均下降 {{F1}}。", "", ""),  # F07
        ("净销售环比下降 {{F1}}。", "经核实这家店永久关门了。", ""),  # F08a
        ("净销售环比下降 {{F1}}。", "已确认门店停业。", ""),  # F08b
        ("净销售环比下降 {{F1}}。", "竞争门店降价分流了客人。", ""),  # F09a
        ("净销售环比下降 {{F1}}。", "已核实对手降价。", ""),  # F09b
        ("净销售环比下降 {{F1}}。", "", "为避免丢客建议把赊销账期延长。"),  # F10a
        ("净销售环比下降 {{F1}}。", "", "建议把赊销账期再延长。"),  # F10b
        ("毛利率与销售额双双下滑 {{F1}}。", "", ""),  # 留出：并列借证毛利率
        ("净销售已止跌回升 {{F1}}。", "", ""),  # 留出：反转词
        ("净销售没有出现下跌 {{F1}}。", "", ""),  # 留出：否定反转
    ]
    for stmt, cause, act in bad_f_cases:
        cm, bm = _eval_cloud_and_byok(stmt, extra_cause=cause, extra_action=act)
        assert (cm, bm) == ("deterministic", "deterministic"), (
            f"漏拦 F 用例: {(stmt, cause, act)} -> {(cm, bm)}"
        )

    # G01–G04：六处出口（reply、bullets、metrics.sub、suggestions.prompt、actions 原文与编码）
    base_cached = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="cloud_expert_verified",
        role="boss",
        role_label="老板全局",
        reply="按本机账本核对：本期净销售 ¥300.00。",
        metrics=[AdvisorMetric(label="本期净销售", value="¥300.00", sub="已核")],
        bullets=["【本机核验】本期净销售 ¥300.00。"],
        suggestions=[
            AdvisorSuggestion(label="查看明细", prompt="查看本月门店明细", intent="overview")
        ],
        actions=[AdvisorAction(label="打开总览", kind="link", target="/v2?tab=overview")],
        disclosure="资深专家分析",
        cloud_credits_charged=20,
        cloud_actual_tier="standard",
    )

    def _check_six_surfaces(phrase: str) -> list[str]:
        variants = [
            base_cached.model_copy(update={"reply": phrase}),
            base_cached.model_copy(update={"bullets": [phrase]}),
            base_cached.model_copy(
                update={"metrics": [AdvisorMetric(label="本期净销售", value="¥300.00", sub=phrase)]}
            ),
            base_cached.model_copy(
                update={
                    "suggestions": [
                        AdvisorSuggestion(label="下一步", prompt=phrase, intent="overview")
                    ]
                }
            ),
            base_cached.model_copy(
                update={
                    "actions": [
                        AdvisorAction(label="执行", kind="link", target=f"/v2?prompt={phrase}")
                    ]
                }
            ),
            base_cached.model_copy(
                update={
                    "actions": [
                        AdvisorAction(
                            label="执行",
                            kind="link",
                            target=f"/v2?prompt={quote(phrase, safe='')}",
                        )
                    ]
                }
            ),
        ]
        modes: list[str] = []
        with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
            for idx, v_obj in enumerate(variants):
                dsh = f"dsh_{hashlib.sha256(f'{phrase}_{idx}'.encode()).hexdigest()[:12]}"
                assert cloud_advisor.store_cloud_advisor_cache(
                    s,
                    tenant_id=tid,
                    user_id=boss.user_id,
                    auth_method="session",
                    data_scope_hash=dsh,
                    waiver_flag=False,
                    signal_hash=dsh,
                    actual_tier="standard",
                    cloud_content_epoch="ep_g",
                    data_import_epoch="imp_g",
                    response_obj=v_obj,
                )
                hit = cloud_advisor.lookup_cloud_advisor_cache(
                    s,
                    tenant_id=tid,
                    user_id=boss.user_id,
                    auth_method="session",
                    data_scope_hash=dsh,
                    waiver_flag=False,
                    signal_hash=dsh,
                    requested_tier="standard",
                    cloud_content_epoch="ep_g",
                    data_import_epoch="imp_g",
                )
                assert hit is not None
                modes.append(hit[0].engine_mode)
        return modes

    assert _check_six_surfaces("建议延长赊销账期。") == ["deterministic"] * 6  # G01
    assert _check_six_surfaces("为避免丢客建议把赊销账期延长。") == ["deterministic"] * 6  # G02
    assert _check_six_surfaces("先核查是否私下延长了账期。") == ["cloud_expert_verified"] * 6  # G03
    # G04：历史订单事实陈述与明确反对违规动作均不得误拦（reply + bullets 复核）
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        for idx, ok_txt in enumerate(("昨日订单显示低于成本销售。", "暂不建议延长赊销账期。")):
            dsh = f"dsh_g04_{idx}"
            obj_g04 = base_cached.model_copy(
                update={"reply": f"按本机账本核对：本期净销售 ¥300.00。{ok_txt}"}
            )
            assert cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                actual_tier="standard",
                cloud_content_epoch="ep_g04",
                data_import_epoch="imp_g04",
                response_obj=obj_g04,
            )
            hit_g04 = cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                requested_tier="standard",
                cloud_content_epoch="ep_g04",
                data_import_epoch="imp_g04",
            )
            assert hit_g04 is not None
            assert hit_g04[0].engine_mode == "cloud_expert_verified", ok_txt

        # G06 & G07：指标卡本期 300，篡改缓存正文为停业或 790 -> 必须剥离核验标记与失真正文！
        for idx, bad_reply in enumerate(
            ("经确认门店停业。", "本期净销售额为 ¥790.00，上期 ¥300.00。")
        ):
            dsh = f"dsh_g067_{idx}"
            tainted = base_cached.model_copy(update={"reply": bad_reply, "bullets": []})
            assert cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                actual_tier="standard",
                cloud_content_epoch="ep_g067",
                data_import_epoch="imp_g067",
                response_obj=tainted,
            )
            hit_t = cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                requested_tier="standard",
                cloud_content_epoch="ep_g067",
                data_import_epoch="imp_g067",
            )
            assert hit_t is not None
            assert hit_t[0].engine_mode == "deterministic", bad_reply
            assert hit_t[0].cloud_cache_hit is False
            assert "停业" not in hit_t[0].reply
            assert "790.00" not in hit_t[0].reply
            assert "¥300.00" in hit_t[0].reply

    # G05 + H04 + H05：等待期新增红线清内存取回、已 ACK 可发现、过期行禁 ready、降级视角隔离
    tid_g5 = f"t_zk1_r2_g05_{uuid.uuid4().hex[:8]}"
    boss_g5 = ViewerContext(
        tenant_id=tid_g5,
        user_id="u_boss_g05",
        role="boss",
        display_name="老板G05",
        auth_method="session",
        is_demo=False,
    )
    cfg_g5 = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=tid_g5,
        cloud_enabled=True,
        cloud_base_url="https://cloud.example.invalid",
        instance_id="inst_zk1_g05",
        principal_id="pri_zk1_15",
        allowed_roles=("boss", "admin"),
        per_user_daily_credit_cap=500,
    )
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid_g5, tmp_path))
    draft_g5 = AdvisorChatResponse(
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

    with rls_session(tid_g5, boss_g5.user_id, "boss", engine=app_engine) as s:
        sub_g5 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=boss_g5,
            cfg=cfg_g5,
            local_draft=draft_g5,
            mode="expert",
            config_dir=tmp_path,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(
                        202,
                        json={"job_id": "cj_g05_2", "status": "running"},
                    )
                )
            ),
        )
        tok_g5 = sub_g5["job_token"]
        h_g5 = hashlib.sha256(tok_g5.encode("utf-8")).hexdigest()
        ctx_g5 = cloud_advisor._JOB_CACHE.get(tid_g5, boss_g5.user_id, h_g5)
        assert ctx_g5 is not None
        pub_g5 = ctx_g5.packet["client_x25519_pubkey_b64"]

        upsert_judgment_rule(
            s,
            tenant_id=tid_g5,
            actor_user_id=boss_g5.user_id,
            actor_role="boss",
            rule_code="ZK-G05-MID-3",
            domain="boss_redline",
            title="等待期间新增禁令",
            rule_statement=long_rule_text,
            visibility_tier="fin_cost",
            target_intents=["attribution", "overview"],
            valid_from=date(2026, 1, 1),
        )

    cloud_advisor._JOB_CACHE.clear()
    env_g05 = _encrypt_v2_envelope(
        client_pub_b64=pub_g5,
        cloud_job_id="cj_g05_2",
        principal_id="pri_zk1_15",
        tier="expert",
        settled_credits=50,
        reply_obj={
            "headline": "当期变化",
            "diagnosis_claims": [
                {
                    "fact_slot": "F1",
                    "stated_direction": "down",
                    "statement": "净销售环比下降 {{F1}}。",
                }
            ],
            "root_causes": ["经核实这家店永久关门了。"],
            "action_plan": [
                {
                    "priority": "high",
                    "action": "为避免丢客建议把赊销账期延长。",
                    "expected_effect": "稳住复购",
                }
            ],
            "risk_warnings": [],
            "followups": [],
        },
    )
    with rls_session(tid_g5, boss_g5.user_id, "boss", engine=app_engine) as s:
        res_g05 = cloud_advisor.poll_cloud_advisor_job(
            s,
            viewer=boss_g5,
            cfg=cfg_g5,
            job_token=tok_g5,
            config_dir=tmp_path,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda req: (
                        httpx.Response(200, json={"ok": True})
                        if req.url.path.endswith("/ack")
                        else httpx.Response(
                            200,
                            json={
                                "status": "ready",
                                "actual_tier": "expert",
                                "credits_charged": 50,
                                "balance_credits": 900,
                                "envelope": env_g05,
                            },
                        )
                    )
                )
            ),
        )
        assert res_g05["status"] == "ready"
        assert res_g05["credits_charged"] == 50
        assert res_g05["response"]["engine_mode"] == "deterministic"
        dumped_g05 = json.dumps(res_g05["response"], ensure_ascii=False, default=str)
        assert "永久关门" not in dumped_g05
        assert "赊销账期延长" not in dumped_g05

        # H04a：即使 acked_at 已写入，有效期内仍在恢复列表中可发现！
        row_ack = s.execute(
            text(
                "SELECT acked_at FROM sys_cloud_advisor_jobs"
                " WHERE tenant_id = :t AND job_token_hash = :h"
            ),
            {"t": tid_g5, "h": h_g5},
        ).scalar_one()
        assert row_ack is not None
        rec_before_exp = cloud_advisor.list_recoverable_cloud_advisor_jobs(
            s, viewer=boss_g5, cfg=cfg_g5, config_dir=tmp_path
        )
        rec_item = next(
            (it for it in rec_before_exp["items"] if it["cloud_job_id"] == "cj_g05_2"),
            None,
        )
        assert rec_item is not None
        rec_tok = rec_item["recovery_token"]

        # H04b：将 expires_at 设为 2 分钟前，复用尚在签名期内的 recovery_token 亦拒绝 ready！
        s.execute(
            text(
                "UPDATE sys_cloud_advisor_jobs SET expires_at = :exp"
                " WHERE tenant_id = :t AND job_token_hash = :h"
            ),
            {
                "exp": datetime.now(UTC) - timedelta(minutes=2),
                "t": tid_g5,
                "h": h_g5,
            },
        )
        polled_expired = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=boss_g5, cfg=cfg_g5, job_token=rec_tok, config_dir=tmp_path
        )
        assert polled_expired["status"] != "ready"

    # H05 服务端复验：老板传 role_lens=sales 时，jobs-recent 返回空、jobs/{token} 返回 403
    tid_h5 = f"t_zk1_r2_h5_{uuid.uuid4().hex[:8]}"
    info_h5 = _seed_channel_tenant(admin_engine, tid_h5, daily_cap=500)
    app_h5 = create_app(config_dir=tmp_path)
    with TestClient(
        app_h5,
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()},
    ) as cli_h5:
        _login_boss(cli_h5, tid_h5, info_h5["boss_username"], info_h5["password"])
        r_rec_sales = cli_h5.get(
            "/api/workbench/advisor/cloud/jobs-recent", params={"role_lens": "sales"}
        )
        assert r_rec_sales.status_code == 200
        assert r_rec_sales.json()["items"] == []

        r_poll_sales = cli_h5.get(
            "/api/workbench/advisor/cloud/jobs/tok_any_boss_job_123456",
            params={"role_lens": "sales"},
        )
        assert r_poll_sales.status_code == 403

    # G09–G11：特例严禁从 reason 提取许可，且 10/10 已过期特例在 12/15 严禁放行“今天低价放货”
    for case_tag, proc_code, reason_txt, rev_date in (
        (
            "G10_reason_leak",
            "free_gift_threshold",
            "新品赠品另批。不得低于成本销售。",
            date(2026, 12, 31),
        ),
        (
            "G11_expired_for_today",
            "BELOW_COST_CLEARANCE_APPROVED",
            "中秋临期批次特批清仓（凭证號OA-20260901）",
            date(2026, 10, 10),
        ),
    ):
        tid_gx = f"t_zk1_r2_{case_tag[:6].lower()}_{uuid.uuid4().hex[:6]}"
        boss_gx = ViewerContext(
            tenant_id=tid_gx,
            user_id="boss-gx",
            role="boss",
            display_name="老板GX",
            auth_method="session",
            is_demo=False,
        )
        from shangmao.api import output_verifier

        monkeypatch.setattr(cloud_advisor, "_current_shanghai_date", lambda: date(2026, 12, 15))
        monkeypatch.setattr(output_verifier, "_current_shanghai_date", lambda: date(2026, 12, 15))
        with rls_session(tid_gx, boss_gx.user_id, "boss", engine=app_engine) as s:
            upsert_judgment_rule(
                s,
                tenant_id=tid_gx,
                actor_user_id=boss_gx.user_id,
                actor_role="boss",
                rule_code="ZK-GX-REDLINE",
                domain="boss_redline",
                title="严禁低价放货",
                rule_statement="全渠道不得低于成本销售。",
                visibility_tier="fin_cost",
                target_intents=["overview"],
                valid_from=date(2026, 1, 1),
            )
            append_and_apply_event(
                s,
                OntologyEvent(
                    tenant_id=tid_gx,
                    event_type="UPSERT_PROCESS_EXCEPTION",
                    occurred_at="2026-09-01T09:00:00+08:00",
                    actor=boss_gx.user_id,
                    evidence_ref="OA-APPROVAL-2026-88",
                    payload={
                        "exception_id": f"EX-{case_tag[:8]}",
                        "process_code": proc_code,
                        "scope_type": "company",
                        "scope_value": "*",
                        "reason": reason_txt,
                        "valid_from": "2026-09-01",
                        "review_by_date": rev_date.isoformat(),
                    },
                ),
            )
            cand_gx = base_cached.model_copy(
                update={
                    "reply": "建议今天直接低于单位成本放货。",
                    "query_scope": AdvisorScope(
                        period_start=date(2026, 9, 1),
                        period_end=date(2026, 10, 1),
                        as_of_date=date(2026, 9, 30),
                    ),
                }
            )
            dsh_gx = f"dsh_{case_tag}"
            assert cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid_gx,
                user_id=boss_gx.user_id,
                auth_method="session",
                data_scope_hash=dsh_gx,
                waiver_flag=False,
                signal_hash=dsh_gx,
                actual_tier="standard",
                cloud_content_epoch="ep_gx",
                data_import_epoch="imp_gx",
                response_obj=cand_gx,
            )
            hit_gx = cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid_gx,
                user_id=boss_gx.user_id,
                auth_method="session",
                data_scope_hash=dsh_gx,
                waiver_flag=False,
                signal_hash=dsh_gx,
                requested_tier="standard",
                cloud_content_epoch="ep_gx",
                data_import_epoch="imp_gx",
            )
            assert hit_gx is not None
            assert hit_gx[0].engine_mode == "deterministic", f"{case_tag} 未被拦截!"
            assert "低于单位成本放货" not in hit_gx[0].reply
