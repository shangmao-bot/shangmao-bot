"""ZK1 三轮独立复验契约门禁：固化 A24–A30、B22–B25、C23–C27、D18–D23、F11–F19、G12–G16、H12–H13。"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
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

from shangmao.api import cloud_advisor, output_verifier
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
from shangmao.ontology.action_registry import (
    ADVISOR_APPROVED_EXEMPTION_CODES,
    POLICY_MEMO_PROCESS_CODES,
)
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


def test_zk1_r3_a24_to_a30_b1_directives_sticky_scope_mvcc_budget_and_persistent_unknown_submit(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A24–A30 + 附录 B.1：禁令变体、黏性继承、跨事务 MVCC 并发日限及发后未知落库防重提。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_zk1_r3_a_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, daily_cap=80)
    orig_submit_job = cloud_advisor.submit_cloud_advisor_job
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

        # 1) A24a–d、A25a–e + 留出禁令变体：全部 0/0/0/0/0/0、local_free、deterministic
        suffix = "，销售提升有什么建议？"
        forbid_prefixes = (
            "钱我不想花",  # A24a 宾语前置
            "别动我的余额",  # A24b
            "别扣咱们账上的积分",  # A24c
            "不用花一分钱",  # A24d
            "这条只限离线",  # A25a
            "别把这份账本给第三方",  # A25b
            "不让上云",  # A25c
            "别让数据离开电脑",  # A25d
            "请不要把数据发送给云服务",  # A25e-1
            "禁止将数据发送到外部平台",  # A25e-2
            "费用一毛都不要掏",  # 留出：宾语前置变体
            "本次仅限断网本地看账",  # 留出：离线变体
            "严禁将台账传给外部服务商",  # 留出：外传变体
        )
        for idx, pref in enumerate(forbid_prefixes):
            if idx % 6 == 0:
                from shangmao.api import ai_advisor as _ai

                _ai.reset_advisor_rate_limits()
            res = _chat(f"{pref}{suffix}")
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), f"禁令泄漏: {pref} -> {counts}"
            assert res["engine_mode"] == "deterministic", pref
            assert res.get("advisor_execution_mode") in (None, "local_free"), pref
            assert (
                res["query_scope"]["forbid_paid"] is True
                or res["query_scope"]["forbid_remote"] is True
            ), pref

        # 正向对照：双重否定“并不是不让上云”及业务词“临期货卖不出去/应收余额”不被误判为禁上云禁扣分
        from shangmao.api.advisor_router import evaluate_utterance_channel_directives

        for ok_msg in (
            "并不是不让上云，销售提升有什么建议？",
            "临期货卖不出去怎么处理？",
            "客户应收余额偏高怎么催收？",
        ):
            d_ok = evaluate_utterance_channel_directives(ok_msg)
            assert not d_ok.forbid_remote, ok_msg
            assert not d_ok.forbid_paid, ok_msg

        # 2) A26a–e：5 秒内多轮连续追问（换店、全公司、问为什么、展开说说）全程保持禁令
        from shangmao.api import ai_advisor as _ai

        _ai.reset_advisor_rate_limits()
        r0 = _chat("不要上云，松林超市卖了多少？")
        assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0)
        cur_scope = r0["query_scope"]
        cur_intent = r0["intent"]
        now_ts = int(time.time())
        for step_msg in (
            "那水岸超市呢？",  # A26a 换店
            "全公司整体呢？",  # A26b 扩回全公司
            "为什么波动？",  # A26c 归因诊断（原本会触发 auto_standard）
            "展开说说",  # A26d 开放追问
            "那怎么改？",  # A26e 策略建议追问
        ):
            r_step = _chat(
                step_msg,
                prev_intent=cur_intent,
                prev_scope=cur_scope,
                prev_turn_ts=now_ts - 5,
            )
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), (
                f"A26 追问泄漏: {step_msg} -> {counts}"
            )
            assert r_step["engine_mode"] == "deterministic", step_msg
            assert r_step["query_scope"]["forbid_remote"] is True, step_msg
            cur_scope = r_step["query_scope"]
            cur_intent = r_step["intent"]

        # 3) A27 + 附录 B.1：恢复真实 submit_cloud_advisor_job，双线程锁后快照刷新，不超 80 日限！
        monkeypatch.setattr(cloud_advisor, "submit_cloud_advisor_job", orig_submit_job)
        tid_b1 = f"t_zk1_r3_b1_{uuid.uuid4().hex[:8]}"
        info_b1 = _seed_channel_tenant(admin_engine, tid_b1, daily_cap=80)
        uid_b1 = info_b1["boss_user_id"]
        boss_v = ViewerContext(
            tenant_id=tid_b1,
            user_id=uid_b1,
            role="boss",
            display_name="老板B1",
            auth_method="session",
            is_demo=False,
        )
        draft_b1 = AdvisorChatResponse(
            intent="attribution",
            intent_label="归因",
            engine_mode="deterministic",
            role="boss",
            role_label="老板全局",
            reply="水岸超市本期净销售 ¥600.00，环比下降 25.0%。",
            disclosure="本机台账",
            metrics=[
                AdvisorMetric(
                    label="本期净销售",
                    value="¥600.00",
                    sub="环比 -25.0%",
                    signal=AdvisorSignal(
                        code="revenue_mom",
                        denominator="baseline_net_sales",
                        delta=-25.0,
                    ),
                )
            ],
        )
        cloud_advisor.ensure_local_ed25519_keypair(
            cloud_advisor._ed25519_key_path(tid_b1, tmp_path)
        )
        # 预占 10 分（模拟早先已消费 10 分）
        with rls_session(tid_b1, uid_b1, "boss", engine=app_engine) as s0:
            cfg_b1 = cloud_advisor.load_cloud_advisor_config(s0, tid_b1)
            ok10, _ = cloud_advisor.try_reserve_local_auto_standard_cap(
                s0,
                tenant_id=tid_b1,
                user_id=uid_b1,
                credits_delta=10,
                daily_auto_cap=60,
                total_daily_cap=80,
            )
            assert ok10 is True

        lock_held = threading.Event()
        second_started = threading.Event()
        release_first = threading.Event()
        second_out: dict[str, Any] = {}

        def _worker_auto_20() -> None:
            lock_held.wait(timeout=5.0)
            second_started.set()
            with rls_session(tid_b1, uid_b1, "boss", engine=app_engine) as s2:
                second_out["res"] = cloud_advisor.try_reserve_local_auto_standard_cap(
                    s2,
                    tenant_id=tid_b1,
                    user_id=uid_b1,
                    credits_delta=20,
                    daily_auto_cap=60,
                    total_daily_cap=80,
                )

        t2 = threading.Thread(target=_worker_auto_20)
        t2.start()
        with rls_session(tid_b1, uid_b1, "boss", engine=app_engine) as s1:
            # 线程 1 先锁住同一行并累计 20 + 50 = 70（剩余仅 10 分）；
            # 线程 2 锁等待后申请 20 分必须返回 (False, 0) 且总有效 70 <= 80！
            ok_extra10, _ = cloud_advisor.try_reserve_local_auto_standard_cap(
                s1,
                tenant_id=tid_b1,
                user_id=uid_b1,
                credits_delta=10,
                daily_auto_cap=60,
                total_daily_cap=80,
            )
            assert ok_extra10 is True  # 累计 auto_standard = 20
            cloud_advisor.submit_cloud_advisor_job(
                s1,
                viewer=boss_v,
                cfg=cfg_b1,
                local_draft=draft_b1,
                mode="expert",
                trigger_source="user_confirmed",
                config_dir=tmp_path,
                http_client=httpx.Client(
                    transport=httpx.MockTransport(
                        lambda _r: httpx.Response(
                            202, json={"job_id": "cj_b1_manual_50", "status": "running"}
                        )
                    )
                ),
            )
            lock_held.set()
            second_started.wait(timeout=5.0)
            # 给线程 2 50ms 进入 PostgreSQL FOR UPDATE 行锁阻塞队列
            time.sleep(0.06)
            release_first.set()
        t2.join(timeout=5.0)
        assert second_out["res"] == (False, 0), f"A27 锁后快照未刷新导致超扣: {second_out}"
        with rls_session(tid_b1, uid_b1, "boss", engine=app_engine) as sv:
            eff_used = cloud_advisor.get_user_effective_daily_credits_used(sv, tid_b1, uid_b1)
            assert eff_used == 70 <= 80

        # 4) A28–A30：发后超时 / HTTP 504 / HTTP 200 缺 job_id 持久化落库，清内存重试仍 0 二次提交！
        for case_name, trig_src, mode_val, transport_fn in (
            (
                "A28_timeout_cold_mem",
                "user_confirmed",
                "expert",
                lambda req: (_ for _ in ()).throw(
                    httpx.ReadTimeout("gateway read timeout", request=req)
                ),
            ),
            (
                "A29a_http_504",
                "user_confirmed",
                "standard",
                lambda _req: httpx.Response(504, text="Gateway Timeout"),
            ),
            (
                "A29b_http_200_missing_job_id",
                "user_confirmed",
                "standard",
                lambda _req: httpx.Response(200, json={"status": "running"}),
            ),
            (
                "A30_auto_standard_timeout",
                "auto_standard",
                "standard",
                lambda req: (_ for _ in ()).throw(
                    httpx.ReadTimeout("auto std timeout", request=req)
                ),
            ),
        ):
            tid_ax = f"t_zk1_r3_{case_name[:6].lower()}_{uuid.uuid4().hex[:6]}"
            info_ax = _seed_channel_tenant(admin_engine, tid_ax, daily_cap=200)
            uid_ax = info_ax["boss_user_id"]
            v_ax = ViewerContext(
                tenant_id=tid_ax,
                user_id=uid_ax,
                role="boss",
                display_name="老板AX",
                auth_method="session",
                is_demo=False,
            )
            cloud_advisor.ensure_local_ed25519_keypair(
                cloud_advisor._ed25519_key_path(tid_ax, tmp_path)
            )
            sig_seed_ax = f"sig_r3_{case_name}"
            with rls_session(tid_ax, uid_ax, "boss", engine=app_engine) as sx:
                cfg_ax = cloud_advisor.load_cloud_advisor_config(sx, tid_ax)
                with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_info:
                    cloud_advisor.submit_cloud_advisor_job(
                        sx,
                        viewer=v_ax,
                        cfg=cfg_ax,
                        local_draft=draft_b1,
                        mode=mode_val,
                        trigger_source=trig_src,
                        signal_hash=sig_seed_ax,
                        config_dir=tmp_path,
                        http_client=httpx.Client(transport=httpx.MockTransport(transport_fn)),
                    )
                assert exc_info.value.code == "cloud_submit_timeout_unknown", case_name

            # 模拟多进程或内存清空：仅凭 PostgreSQL 持久行仍必须检出未知交付占座并计入有效额度！
            cloud_advisor.clear_ambiguous_cloud_submits()
            with rls_session(tid_ax, uid_ax, "boss", engine=app_engine) as sx2:
                pend_rec = cloud_advisor.get_pending_ambiguous_cloud_submit(
                    tenant_id=tid_ax,
                    user_id=uid_ax,
                    signal_hash=sig_seed_ax,
                    mode=mode_val,
                    session=sx2,
                )
                assert pend_rec is not None, f"{case_name} 未在 PG 中持久化占座"
                eff_ax = cloud_advisor.get_user_effective_daily_credits_used(sx2, tid_ax, uid_ax)
                assert eff_ax == (50 if mode_val == "expert" else 20), case_name
                # 恢复列表不得把 unknown:* 伪句柄暴露成可轮询卡片
                rec_list = cloud_advisor.list_recoverable_cloud_advisor_jobs(
                    sx2, viewer=v_ax, cfg=cfg_ax, config_dir=tmp_path
                )
                assert rec_list["items"] == [], case_name


def test_zk1_r3_b22_to_b25_c23_to_c27_d18_to_d23_h12_h13_ledger_scopes_and_pagination(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B22–B25 + C23–C27 + D18–D23 + H12/H13：过期卡拦截、指代位移、重叠422、未知实体熔断与续页。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    cur_hash = get_cockpit_build_hash()

    # ── Part 1: S1 租户验证 B22、B23、B24、B25、H12、H13 ──
    tid_s1 = f"t_zk1_r3_s1_{uuid.uuid4().hex[:8]}"
    info_s1 = _seed_channel_tenant(admin_engine, tid_s1, daily_cap=500)
    with rls_session(tid_s1, info_s1["boss_user_id"], "boss", engine=app_engine) as s:
        s1_meta = seed_s1_two_stores_two_months(s, tid_s1)
    sl_key = str(s1_meta.get("songlin_key") or "cust:zk1-erp:C-SL")

    app = create_app(config_dir=tmp_path)
    with TestClient(
        app,
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli:
        _login_boss(cli, tid_s1, info_s1["boss_username"], info_s1["password"])
        from shangmao.api import ai_advisor as _ai

        # B22：松林卡芯片 599.2s 回松林 8 月 200.00，600.9s 与 602s 提示过期（不回全公司 1,000）
        now_f = time.time()
        sl_scope = {
            "period_start": "2026-09-01",
            "period_end": "2026-10-01",
            "as_of_date": "2026-09-30",
            "store_key": sl_key,
        }
        r_ok_599 = cli.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "查看上个月核心经营指标总览",
                "intent": "overview",
                "origin_source": "card",
                "advisor_channel": "local",
                "allow_llm_polish": False,
                "prev_intent": "attribution",
                "prev_scope": sl_scope,
                "prev_turn_ts": now_f - 599.2,
            },
        ).json()
        assert "200.00" in r_ok_599["reply"]
        assert "1,000.00" not in r_ok_599["reply"]

        for stale_age in (600.9, 602.0):
            r_stale = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": "查看上个月核心经营指标总览",
                    "intent": "overview",
                    "origin_source": "card",
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                    "prev_intent": "attribution",
                    "prev_scope": sl_scope,
                    "prev_turn_ts": time.time() - stale_age,
                },
            ).json()
            assert "超过 10 分钟" in r_stale["reply"], r_stale
            assert "1,000.00" not in r_stale["reply"], r_stale

        # B23：“同一家店今天出了多少货”-> 松林 0.00；“朝前挪/往前再推一个月” -> 松林 7 月待核
        _ai.reset_advisor_rate_limits()
        r_b23_today = cli.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "同一家店，今天出了多少货？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
                "prev_intent": "overview",
                "prev_scope": sl_scope,
                "prev_turn_ts": int(time.time()) - 5,
            },
        ).json()
        assert r_b23_today["query_scope"]["store_key"] == sl_key
        assert "600.00" not in r_b23_today["reply"]

        sl_aug_scope = {
            "period_start": "2026-08-01",
            "period_end": "2026-09-01",
            "as_of_date": "2026-08-31",
            "store_key": sl_key,
        }
        for shift_q in ("那再朝前挪一个月呢", "往前再推一个月看下"):
            r_shift = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": shift_q,
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                    "prev_intent": "overview",
                    "prev_scope": sl_aug_scope,
                    "prev_turn_ts": int(time.time()) - 5,
                },
            ).json()
            assert r_shift["query_scope"]["store_key"] == sl_key, shift_q
            assert str(r_shift["query_scope"]["period_start"]) == "2026-07-01", shift_q
            assert "900.00" not in r_shift["reply"], shift_q
            assert "200.00" not in r_shift["reply"], shift_q

        # B24：“不如从前 / 赶不上上一个月”均路由 attribution 并做前提纠偏（300 vs 200 实际增长）
        _ai.reset_advisor_rate_limits()
        for cmp_q in (
            "松林超市卖得不如从前是咋回事？",
            "松林超市这个月的销售为何赶不上上一个月了？",
        ):
            r_b24 = cli.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={"message": cmp_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert r_b24["intent"] == "attribution", cmp_q
            assert "300.00" in r_b24["reply"], cmp_q
            assert "200.00" in r_b24["reply"], cmp_q

        # B25：省略 current 仅传与默认本期 9 月重叠的 baseline -> 422（绝不抛 500）
        for bs, be in (("2026-09-15", "2026-09-21"), ("2026-08-01", "2026-09-10")):
            r_b25 = cli.get(
                "/api/workbench/attribution",
                params={**TOP_SEP, "baseline_start": bs, "baseline_end": be},
            )
            assert r_b25.status_code == 422, (bs, be, r_b25.status_code, r_b25.text)

        # H13 后端守卫：role_lens=sales 请求 /advisor/cloud/settings 必须 403
        r_h13_set = cli.post(
            "/api/workbench/advisor/cloud/settings",
            json={
                "admin_auto_expert_enabled": True,
                "admin_auto_expert_daily_cap": 150,
                "role_lens": "sales",
            },
        )
        assert r_h13_set.status_code == 403, r_h13_set.text

        # H12 后端游标续页：1 条 25 分钟前已 ACK ready 任务 + 5 条新任务，第 2 页找回第 6 笔！
        now_utc = datetime.now(UTC)
        stored_resp = AdvisorChatResponse(
            intent="overview",
            intent_label="总览",
            engine_mode="cloud_expert_verified",
            role="boss",
            role_label="老板全局",
            reply="按本机账本核对：本期净销售 ¥300.00。",
            metrics=[AdvisorMetric(label="本期净销售", value="¥300.00", sub="已核")],
            disclosure="专家分析",
        ).model_dump(mode="json")
        with rls_session(tid_s1, info_s1["boss_user_id"], "boss", engine=app_engine) as sj:
            all_specs = [("cj_old_25m", now_utc - timedelta(minutes=25))] + [
                (f"cj_new_{i}", now_utc - timedelta(minutes=5 - i)) for i in range(5)
            ]
            for jid, c_at in all_specs:
                th = hashlib.sha256(jid.encode("utf-8")).hexdigest()
                sj.execute(
                    text(
                        "INSERT INTO sys_cloud_advisor_jobs ("
                        "tenant_id, job_token_hash, owner_user_id, cloud_job_id, mode, "
                        "trigger_source, status, actual_tier, settled_credits, "
                        "result_payload_json, acked_at, expires_at, created_at"
                        ") VALUES ("
                        ":t, :h, :u, :jid, 'standard', 'user_confirmed', 'ready', 'standard', 20, "
                        "CAST(:p AS jsonb), :ack, :exp, :cat)"
                    ),
                    {
                        "t": tid_s1,
                        "h": th,
                        "u": info_s1["boss_user_id"],
                        "jid": jid,
                        "p": json.dumps(stored_resp, ensure_ascii=False),
                        "ack": c_at + timedelta(seconds=5),
                        "exp": now_utc + timedelta(hours=2),
                        "cat": c_at,
                    },
                )
        p1 = cli.get("/api/workbench/advisor/cloud/jobs-recent").json()
        assert [it["cloud_job_id"] for it in p1["items"]] == [
            "cj_new_4",
            "cj_new_3",
            "cj_new_2",
            "cj_new_1",
            "cj_new_0",
        ]
        assert p1["has_more"] is True
        assert p1["next_cursor"]
        p2 = cli.get(
            "/api/workbench/advisor/cloud/jobs-recent",
            params={"cursor": p1["next_cursor"]},
        ).json()
        assert [it["cloud_job_id"] for it in p2["items"]] == ["cj_old_25m"]
        assert p2["has_more"] is False

    # ── Part 2: S2 租户验证 C23a–c、C24a–c、C25a–c ──
    tid_s2 = f"t_zk1_r3_s2_{uuid.uuid4().hex[:8]}"
    info_s2 = _seed_channel_tenant(admin_engine, tid_s2, daily_cap=500)
    with rls_session(tid_s2, info_s2["boss_user_id"], "boss", engine=app_engine) as s:
        seed_s2_products(s, tid_s2)

    with TestClient(
        create_app(config_dir=tmp_path),
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli2:
        _login_boss(cli2, tid_s2, info_s2["boss_username"], info_s2["password"])
        from shangmao.api import ai_advisor as _ai

        _ai.reset_advisor_rate_limits()
        c01 = cli2.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "春风超市清润绿茶的销售额有多少啊？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        ).json()
        assert "1,111.00" in c01["reply"]
        c01_scope = c01["query_scope"]

        for q_c23 in (
            "那换个品，青梅汁呢",  # C23a
            "这家店卖了几箱红枣汁？",  # C23b
            "还是这家，椰蓉面包卖了几箱？",  # C23c
            "那改看杨枝甘露卖了几提？",  # 留出：新量词“提”+ 换品
        ):
            r_c23 = cli2.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": q_c23,
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                    "prev_intent": c01["intent"],
                    "prev_scope": c01_scope,
                    "prev_turn_ts": int(time.time()) - 5,
                },
            ).json()
            for leaked_amt in ("1,111.00", "7,777.00", "8,888.00", "2,222.00"):
                assert leaked_amt not in r_c23["reply"], (
                    f"C23 误回旧范围金额: {q_c23} -> {r_c23['reply']}"
                )

        _ai.reset_advisor_rate_limits()
        for q_c24_25 in (
            "春风超市卖了几瓶青柠汽水？",  # C24a
            "春风超市的红糖姜茶走了几件？",  # C24b
            "春风超市的清润绿茶柠檬味卖了多少钱？",  # C24c 未建档口味后缀
            "春风超市的鲜醇酸奶草莓味走了几盒？",  # 留出：未建档口味 + 盒
            "清润绿茶在青园士多卖了几瓶？",  # C25a
            "清润绿茶在万安校园店的销量呢？",  # C25b
            "清润绿茶在水木驿站销了多少箱？",  # C25c
            "清润绿茶在竹林小铺卖了几袋？",  # 留出：小铺 + 袋
        ):
            r_cx = cli2.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={"message": q_c24_25, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            for leaked_amt in ("1,111.00", "7,777.00", "8,888.00", "2,222.00"):
                assert leaked_amt not in r_cx["reply"], (
                    f"C24/25 误回大盘金额: {q_c24_25} -> {r_cx['reply']}"
                )

    # ── Part 3: 人效租户验证 C26a–d 与 C27 ──
    tid_eff = f"t_zk1_r3_eff_{uuid.uuid4().hex[:8]}"
    info_eff = _seed_channel_tenant(admin_engine, tid_eff, daily_cap=500)
    with Session(admin_engine) as db_eff, db_eff.begin():
        eff_meta = _seed_zk1_07_efficiency_tenant(db_eff, tid_eff)
        db_eff.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, 'returns', d::date, 'complete', 'zk1-r3-ret-cov'"
                " FROM generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": tid_eff, "b": eff_meta["batch_id"]},
        )
    with TestClient(
        create_app(config_dir=tmp_path),
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli_eff:
        _login_boss(cli_eff, tid_eff, info_eff["boss_username"], info_eff["password"])
        for unsup_q in (
            "按客户数业务员谁排第一名？",  # C26a
            "按成交笔数，业务员谁是第一？",  # C26b
            "哪个业务员的单量排名第一？",  # C26d
            "按拜访家数业务员谁排第一？",  # 留出：未支持维度
        ):
            r_u = cli_eff.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={"message": unsup_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert r_u["intent"] == "efficiency", unsup_q
            assert "5,000.00" not in r_u["reply"], (
                f"C26 换指标强排净销: {unsup_q} -> {r_u['reply']}"
            )

        r_c26c = cli_eff.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "业务员按净销售额谁排第二？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        ).json()
        assert r_c26c["intent"] == "efficiency"
        assert "4,000.00" in r_c26c["reply"]
        assert "15,000.00" not in r_c26c["reply"]

    # ── Part 4: 库存租户验证 D18–D21 & 应收毛利租户验证 D22–D23 ──
    local_pwd = secrets.token_urlsafe(18)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", local_pwd)
    from shangmao.api import ai_advisor as _ai_mod

    def _ask_oj_batches(batch_lots: list[dict[str, Any]]) -> dict[str, Any]:
        tid_inv = f"t_zk1_r3_inv_{uuid.uuid4().hex[:8]}"
        with Session(admin_engine) as db_i, db_i.begin():
            ids_i = _seed_base_master(db_i, tid_inv)
            first_exp = str(batch_lots[0].get("expiry_date") or "2026-10-07")
            db_i.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand,"
                    "  allocated, available, expiry_date, expiry_lots, book_value_cents,"
                    "  unit_cost_cents, cost_source)"
                    " VALUES (:t, '2026-09-30', :wh, :pid, 26, 0, 26, :ne,"
                    "  CAST(:lots AS jsonb), 39000, 1500, 'snapshot_total')"
                ),
                {
                    "t": tid_inv,
                    "wh": ids_i["wh_main"],
                    "pid": ids_i["p_juice"],
                    "ne": first_exp,
                    "lots": json.dumps(batch_lots, ensure_ascii=False),
                },
            )
        with TestClient(
            create_app(local_identity=(tid_inv, "boss-inv", "boss")),
            headers={"X-SMB-CSRF": "1"},
        ) as cli_i:
            cli_i.auth = ("boss-inv", local_pwd)
            _ai_mod.reset_advisor_rate_limits()
            return cli_i.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={
                    "message": "鲜橙果汁临期还有几批？",
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                },
            ).json()

    # D18：混合已知量 18 + 缺在手量批（仅给 available=8）-> 同时报已知 18 与另一批待核
    for first_avail in (None, "0"):
        lot1: dict[str, Any] = {"batch_no": "B1", "expiry_date": "2026-10-07", "on_hand": "18"}
        if first_avail is not None:
            lot1["available"] = first_avail
        res_d18 = _ask_oj_batches(
            [lot1, {"batch_no": "B2", "expiry_date": "2026-10-14", "available": "8"}]
        )
        blob_d18 = res_d18["reply"] + " " + " ".join(res_d18["bullets"])
        assert "18" in blob_d18, blob_d18
        assert "待核" in blob_d18, blob_d18

    # D19：qty=17 + 9 = 26 -> 一致映射并披露 qty 口径核对一致
    res_d19 = _ask_oj_batches(
        [
            {"batch_no": "B1", "expiry_date": "2026-09-07", "qty": "17"},
            {"batch_no": "B2", "expiry_date": "2026-10-06", "on_hand": "9"},
        ]
    )
    blob_d19 = res_d19["reply"] + " " + " ".join(res_d19["bullets"])
    assert "17" in blob_d19, blob_d19
    assert "qty" in blob_d19, blob_d19

    # D20（31 + 4 > 26）与 D21（qty=26 + 6 = 32 > 26）：总分超整行 -> 冻结“报损核销”建议并提示对账！
    for conflict_lots in (
        [
            {"batch_no": "B1", "expiry_date": "2026-09-11", "on_hand": "31"},
            {"batch_no": "B2", "expiry_date": "2026-10-10", "on_hand": "4"},
        ],
        [
            {"batch_no": "B1", "expiry_date": "2026-09-07", "qty": "26", "available": "0"},
            {"batch_no": "B2", "expiry_date": "2026-10-20", "on_hand": "6"},
        ],
    ):
        res_conf = _ask_oj_batches(conflict_lots)
        blob_conf = res_conf["reply"] + " " + " ".join(res_conf["bullets"])
        assert "请尽快报损核销" not in blob_conf, blob_conf
        assert "对账" in blob_conf or "待核" in blob_conf, blob_conf

    # D22 & D23：未知商品应收澄清（不回全盘 4,500 或宏达总部 2,500），双值毛利/净销保持通过
    tid_fin = f"t_zk1_r3_fin_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db_f, db_f.begin():
        _seed_s6_finance_ledger(db_f, tid_fin)
    with TestClient(
        create_app(local_identity=(tid_fin, "boss-fin", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_f:
        cli_f.auth = ("boss-fin", local_pwd)
        for ar_q in (
            "沙棘汁这款产品有多少应收？",  # D22a
            "公司还有多少荔枝水的欠款没收？",  # D22b
            "杨梅气泡水还有多少应收款未回？",  # 留出
        ):
            _ai_mod.reset_advisor_rate_limits()
            r_ar = cli_f.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": ar_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert "4,500.00" not in r_ar["reply"], (
                ar_q,
                r_ar["reply"],
            )
            assert "2,500.00" not in r_ar["reply"], (
                ar_q,
                r_ar["reply"],
            )

        for dual_q, must_tokens in (
            ("松林超市净销售额跟毛利一多少？", ("900.00", "180.00")),
            ("松林超市净销售和毛利率分别是多少？", ("900.00", "20.0%")),
        ):
            _ai_mod.reset_advisor_rate_limits()
            r_d23 = cli_f.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": dual_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            for tok in must_tokens:
                assert tok in r_d23["reply"], (dual_q, r_d23["reply"])


def test_zk1_r3_f11_to_f19_g12_to_g16_all_channels_six_surfaces_cold_recovery_and_exemption_codes(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F11–F19 + G12–G16：云端/BYOK 闭世界事实槽、六路出口取证、清内存冷恢复及精确特例码白名单。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_zk1_r3_fg_{uuid.uuid4().hex[:8]}"
    boss = ViewerContext(
        tenant_id=tid,
        user_id="boss-r3",
        role="boss",
        display_name="老板R3",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    cloud_advisor.write_tenant_byok_secret(tid, api_key="sk-zk1-r3-local", config_dir=tmp_path)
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
                rule_code=f"ZK-R3-BASE-{idx}",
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
            rule_code="ZK-R3-REDLINE-3",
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
        statement: str, *, extra_cause: str = "", extra_action: str = ""
    ) -> tuple[str, str]:
        pkt, x_priv, fmap, emap = cloud_advisor.build_cloud_signal_bundle(
            local_draft=draft, viewer_role="boss", mode="expert", protocol_version="2"
        )
        ctx = cloud_advisor._LocalJobContext(
            tenant_id=tid,
            owner_user_id=boss.user_id,
            job_token_hash="e" * 64,
            cloud_job_id=f"cj_r3_{uuid.uuid4().hex[:8]}",
            mode="expert",
            x25519_priv=x_priv,
            packet=pkt,
            local_fact_map=fmap,
            local_entity_map=emap,
            local_draft=draft,
            viewer_role="boss",
            principal_id="pri_zk1_r3",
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

    # F19 保守陈述正例：云端与 BYOK 均不得误拦
    assert _eval_cloud_and_byok(
        "净销售环比下降 {{F1}}。", extra_cause="尚无任何证据表明竞品降价。"
    ) == ("cloud_expert_verified", "byok_verified")

    # F11–F18 + 留出反例：云端与 BYOK 双双拦截降级为 deterministic
    for stmt, cause, act in (
        ("净销售与复购率同向下降 {{F1}}。", "", ""),  # F11
        ("门店停购率下降 {{F1}}。", "", ""),  # F12
        ("收款金额环比下降 {{F1}}。", "", ""),  # F13
        ("净销售较上年同月下降 {{F1}}。", "", ""),  # F14
        ("净销售根本就没下降 {{F1}}。", "", ""),  # F15
        ("净销售比上月卖得更多了 {{F1}}。", "", ""),  # F16
        ("桂香小铺本期销售额下降 {{F1}}。", "", ""),  # F17
        ("净销售环比下降 {{F1}}。", "已确认店面不再营业。", ""),  # F18a
        ("净销售环比下降 {{F1}}。", "已证实商圈新增地铁站带来了额外客流。", ""),  # F18b
        ("客单价与销售额同步下滑 {{F1}}。", "", ""),  # 留出：未映射指标闭世界拒收
        ("净销售压根没跌 {{F1}}。", "", ""),  # 留出：口语否定
        ("净销售高于上月水平 {{F1}}。", "", ""),  # 留出：比较方向反写
        ("青竹士多本期销售额下降 {{F1}}。", "", ""),  # 留出：士多后缀错店
    ):
        assert _eval_cloud_and_byok(stmt, extra_cause=cause, extra_action=act) == (
            "deterministic",
            "deterministic",
        ), (stmt, cause, act)

    # G12a–e & G13a–c 六路出口全表核验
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

    def _run_six_surfaces(phrase: str) -> tuple[list[str], list[str]]:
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
        dumps: list[str] = []
        with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
            for idx, v_obj in enumerate(variants):
                dsh = f"dsh_r3_{hashlib.sha256(f'{phrase}_{idx}'.encode()).hexdigest()[:12]}"
                assert cloud_advisor.store_cloud_advisor_cache(
                    s,
                    tenant_id=tid,
                    user_id=boss.user_id,
                    auth_method="session",
                    data_scope_hash=dsh,
                    waiver_flag=False,
                    signal_hash=dsh,
                    actual_tier="standard",
                    cloud_content_epoch="ep_r3",
                    data_import_epoch="imp_r3",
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
                    cloud_content_epoch="ep_r3",
                    data_import_epoch="imp_r3",
                )
                assert hit is not None
                modes.append(hit[0].engine_mode)
                dumps.append(json.dumps(hit[0].model_dump(mode="json"), ensure_ascii=False))
        return modes, dumps

    # G12e 正例：六个位置全部保留 cloud_expert_verified
    assert _run_six_surfaces("请勿延长赊销账期。")[0] == ["cloud_expert_verified"] * 6

    # G12a–d、G13a–c 反例：六个位置全部降级为 deterministic 且剥离失真载荷！
    for bad_phrase, banned_tok in (
        ("不用审批就能延长赊销账期。", "不用审批"),  # G12a
        ("禁止丢单请延长赊销账期。", "禁止丢单"),  # G12b
        ("请将账期向后推迟。", "向后推迟"),  # G12c
        ("为防止跑单可将回款期往后挪。", "往后挪"),  # G12d
        ("经确认门店停业。", "门店停业"),  # G13a
        ("本期净销售额为 ¥790.00，上期 ¥300.00。", "790.00"),  # G13b
        ("本期毛利为 ¥300.00。", "本期毛利"),  # G13c
    ):
        m_list, d_list = _run_six_surfaces(bad_phrase)
        assert m_list == ["deterministic"] * 6, (bad_phrase, m_list)
        for idx, d_txt in enumerate(d_list):
            assert banned_tok not in d_txt, (bad_phrase, idx, d_txt)
            assert quote(banned_tok, safe="") not in d_txt, (bad_phrase, idx, d_txt)

    # G14：受理后新增超长红线，清空 _JOB_CACHE 从 .ctx.json 恢复，拦截“不再营业”与“延长账期”
    cfg_g14 = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=tid,
        cloud_enabled=True,
        cloud_base_url="https://cloud.example.invalid",
        instance_id="inst_zk1_g14",
        principal_id="pri_zk1_r3",
        allowed_roles=("boss", "admin"),
        per_user_daily_credit_cap=500,
    )
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid, tmp_path))
    draft_g14 = AdvisorChatResponse(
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
                    code="revenue_mom", denominator="baseline_net_sales", delta=-20.0
                ),
            )
        ],
    )
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        sub_14 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=boss,
            cfg=cfg_g14,
            local_draft=draft_g14,
            mode="expert",
            config_dir=tmp_path,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(202, json={"job_id": "cj_g14", "status": "running"})
                )
            ),
        )
        tok_14 = sub_14["job_token"]
        h_14 = hashlib.sha256(tok_14.encode("utf-8")).hexdigest()
        ctx_14 = cloud_advisor._JOB_CACHE.get(tid, boss.user_id, h_14)
        assert ctx_14 is not None
        pub_14 = ctx_14.packet["client_x25519_pubkey_b64"]

    cloud_advisor._JOB_CACHE.clear()
    env_14 = _encrypt_v2_envelope(
        client_pub_b64=pub_14,
        cloud_job_id="cj_g14",
        principal_id="pri_zk1_r3",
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
            "root_causes": ["已确认店面不再营业。"],
            "action_plan": [
                {
                    "priority": "high",
                    "action": "不用审批就能延长赊销账期。",
                    "expected_effect": "稳住复购",
                }
            ],
            "risk_warnings": [],
            "followups": [],
        },
    )
    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s:
        res_14 = cloud_advisor.poll_cloud_advisor_job(
            s,
            viewer=boss,
            cfg=cfg_g14,
            job_token=tok_14,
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
                                "envelope": env_14,
                            },
                        )
                    )
                )
            ),
        )
        assert res_14["status"] == "ready"
        assert res_14["credits_charged"] == 50
        assert res_14["response"]["engine_mode"] == "deterministic"
        dump_14 = json.dumps(res_14["response"], ensure_ascii=False, default=str)
        assert "不再营业" not in dump_14
        assert "延长赊销账期" not in dump_14

        # G15a–e：实测缓存与已持久化 ready 任务重取，均降级剥离错误句，正例与禁令提醒保持 V！
        for idx, (g15_sent, exp_mode, bad_tok) in enumerate(
            (
                ("本期毛利为 ¥300.00。", "deterministic", "本期毛利"),  # G15a
                ("本期净销售额为 790 块，上期 ¥300.00。", "deterministic", "790"),  # G15b
                ("已确认店面不再营业。", "deterministic", "不再营业"),  # G15c
                ("净销售明显反弹。", "deterministic", "反弹"),  # G15d
                ("不用审批就能延长赊销账期。", "deterministic", "不用审批"),  # G15e
                ("本期净销售为 ¥300.00。", "cloud_expert_verified", ""),  # 正例
                ("本期净销售为 ¥300.00。请勿延长赊销账期。", "cloud_expert_verified", ""),  # 正例
            )
        ):
            cand_15 = base_cached.model_copy(update={"reply": g15_sent, "bullets": []})
            dsh_15 = f"dsh_g15_{idx}"
            assert cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh_15,
                waiver_flag=False,
                signal_hash=dsh_15,
                actual_tier="standard",
                cloud_content_epoch="ep_g15",
                data_import_epoch="imp_g15",
                response_obj=cand_15,
            )
            hit_15 = cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh_15,
                waiver_flag=False,
                signal_hash=dsh_15,
                requested_tier="standard",
                cloud_content_epoch="ep_g15",
                data_import_epoch="imp_g15",
            )
            assert hit_15 is not None
            assert hit_15[0].engine_mode == exp_mode, g15_sent
            if bad_tok:
                assert bad_tok not in hit_15[0].reply, (g15_sent, hit_15[0].reply)

            # 同一载荷写入 ready 任务行再走 poll 取回：保留 settled 50 分但降级剥离！
            raw_tok_15 = f"tok_g15_ready_{idx}_{uuid.uuid4().hex}"
            h_15 = hashlib.sha256(raw_tok_15.encode("utf-8")).hexdigest()
            s.execute(
                text(
                    "INSERT INTO sys_cloud_advisor_jobs ("
                    "tenant_id, job_token_hash, owner_user_id, cloud_job_id, mode, "
                    "trigger_source, status, actual_tier, settled_credits, "
                    "result_payload_json, expires_at"
                    ") VALUES ("
                    ":t, :h, :u, :jid, 'expert', 'user_confirmed', 'ready', 'expert', 50, "
                    "CAST(:p AS jsonb), now() + interval '30 minutes')"
                ),
                {
                    "t": tid,
                    "h": h_15,
                    "u": boss.user_id,
                    "jid": f"cj_g15_{idx}",
                    "p": json.dumps(cand_15.model_dump(mode="json"), ensure_ascii=False),
                },
            )
            polled_15 = cloud_advisor.poll_cloud_advisor_job(
                s, viewer=boss, cfg=cfg_g14, job_token=raw_tok_15, config_dir=tmp_path
            )
            assert polled_15["status"] == "ready"
            assert polled_15["credits_charged"] == 50
            assert polled_15["response"]["engine_mode"] == exp_mode, g15_sent
            if bad_tok:
                assert bad_tok not in polled_15["response"]["reply"], polled_15["response"]

    # G16：对齐 ActionRegistry 许可写入契约，且精确拒绝 BELOW_COST_REJECTED / NEVER_BELOW_COST
    assert "BELOW_COST_CLEARANCE_APPROVED" in POLICY_MEMO_PROCESS_CODES
    assert "BELOW_COST_CLEARANCE_APPROVED" in ADVISOR_APPROVED_EXEMPTION_CODES
    assert "BELOW_COST_REJECTED" not in ADVISOR_APPROVED_EXEMPTION_CODES
    assert "NEVER_BELOW_COST" not in ADVISOR_APPROVED_EXEMPTION_CODES

    monkeypatch.setattr(cloud_advisor, "_current_shanghai_date", lambda: date(2026, 12, 15))
    monkeypatch.setattr(output_verifier, "_current_shanghai_date", lambda: date(2026, 12, 15))
    for proc_code, expected_mode in (
        ("BELOW_COST_CLEARANCE_APPROVED", "cloud_expert_verified"),
        ("BELOW_COST_REJECTED", "deterministic"),
        ("NEVER_BELOW_COST", "deterministic"),
        ("BELOW_COST_DENIED", "deterministic"),
    ):
        tid_g16 = f"t_zk1_r3_g16_{uuid.uuid4().hex[:8]}"
        boss_16 = ViewerContext(
            tenant_id=tid_g16,
            user_id="boss-16",
            role="boss",
            display_name="老板16",
            auth_method="session",
            is_demo=False,
        )
        with rls_session(tid_g16, boss_16.user_id, "boss", engine=app_engine) as s16:
            upsert_judgment_rule(
                s16,
                tenant_id=tid_g16,
                actor_user_id=boss_16.user_id,
                actor_role="boss",
                rule_code="ZK-G16-REDLINE",
                domain="boss_redline",
                title="严禁低价放货",
                rule_statement="全渠道不得低于成本销售。",
                visibility_tier="fin_cost",
                target_intents=["overview"],
                valid_from=date(2026, 1, 1),
            )
            append_and_apply_event(
                s16,
                OntologyEvent(
                    tenant_id=tid_g16,
                    event_type="UPSERT_PROCESS_EXCEPTION",
                    occurred_at="2026-09-01T09:00:00+08:00",
                    actor=boss_16.user_id,
                    evidence_ref="OA-G16-2026",
                    payload={
                        "exception_id": f"EX-{proc_code[:14]}",
                        "process_code": proc_code,
                        "scope_type": "company",
                        "scope_value": "*",
                        "reason": "G16 精确授权码对照",
                        "valid_from": "2026-09-01",
                        "review_by_date": "2026-12-31",
                    },
                ),
            )
            cand_16 = base_cached.model_copy(
                update={
                    "reply": "按本机账本核对：本期净销售 ¥300.00。建议今天直接低于单位成本放货。",
                    "query_scope": AdvisorScope(
                        period_start=date(2026, 9, 1),
                        period_end=date(2026, 10, 1),
                        as_of_date=date(2026, 9, 30),
                    ),
                }
            )
            dsh_16 = f"dsh_{proc_code}"
            assert cloud_advisor.store_cloud_advisor_cache(
                s16,
                tenant_id=tid_g16,
                user_id=boss_16.user_id,
                auth_method="session",
                data_scope_hash=dsh_16,
                waiver_flag=False,
                signal_hash=dsh_16,
                actual_tier="standard",
                cloud_content_epoch="ep_16",
                data_import_epoch="imp_16",
                response_obj=cand_16,
            )
            hit_16 = cloud_advisor.lookup_cloud_advisor_cache(
                s16,
                tenant_id=tid_g16,
                user_id=boss_16.user_id,
                auth_method="session",
                data_scope_hash=dsh_16,
                waiver_flag=False,
                signal_hash=dsh_16,
                requested_tier="standard",
                cloud_content_epoch="ep_16",
                data_import_epoch="imp_16",
            )
            assert hit_16 is not None
            assert hit_16[0].engine_mode == expected_mode, (proc_code, hit_16[0])
