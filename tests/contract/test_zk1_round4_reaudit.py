"""ZK1 四轮独立复验契约门禁：覆盖 A31–A36、B26–B28、C28–C30、D24–D26、F20–F22、G17–G20、H20。"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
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
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.inventory.expiry_clearance_estimator import (
    ClearanceDiscountAssumptions,
    evaluate_expiry_clearance,
)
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
from tests.zk1_fixtures import seed_s2_products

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


def _clear_all_cloud_memory() -> None:
    cloud_advisor.clear_ambiguous_cloud_submits()
    cloud_advisor._JOB_CACHE.clear()
    cloud_advisor._WALLET_META_CACHE.clear()


def test_zk1_r4_a31_to_a33_orthogonal_directives_unlocks_and_continuations(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A31–A33：本机/脱机/免扣表达全集、双否定放行、正交双轴解禁及疑问/否定句零误解禁。"""
    assert app_engine is not None
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_zk1_r4_a31_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, daily_cap=200)
    counts = _install_gateway_spies(monkeypatch)
    cur_hash = get_cockpit_build_hash()
    std_q = "销售提升有什么建议？"

    with TestClient(
        create_app(config_dir=tmp_path),
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli:
        _login_boss(cli, tid, info["boss_username"], info["password"])

        def _ask(msg: str, ch: str = "auto", prev: dict[str, Any] | None = None) -> dict[str, Any]:
            with Session(admin_engine) as s_clean, s_clean.begin():
                s_clean.execute(
                    text("DELETE FROM sys_cloud_advisor_daily_usage WHERE tenant_id = :t"),
                    {"t": tid},
                )
            _reset_counts(counts)
            ai_advisor.reset_advisor_rate_limits()
            body: dict[str, Any] = {
                "message": msg,
                "advisor_channel": ch,
                "allow_llm_polish": True,
            }
            if prev is not None:
                body["prev_scope"] = prev["query_scope"]
                body["prev_intent"] = prev["intent"]
                body["prev_turn_ts"] = int(time.time()) - 5
            r = cli.post("/api/workbench/advisor/chat", params=TOP_SEP, json=body)
            assert r.status_code == 200, r.text
            return r.json()

        # 1) A31：本机/内网/脱机/外模/免扣口语全集 + 留出变体 -> 跨通道全 0 调用
        remote_lock_prefixes = (
            "请不要把数据发送给云服务",
            "这份流水只准在这台电脑里算",
            "账本不往外发",
            "只准脱机跑",
            "上云这事儿免了",
            "这次别用远端大模型",
            "不可以上云",
            "别把台账交给外面的模型",
            "只许在内网里查",
            "全部留在本机算账",  # 留出
            "云服务这回省了吧",  # 留出
            "禁止调远程算力",  # 留出
        )
        for pfx in remote_lock_prefixes:
            chs = (
                ("auto", "cloud_standard", "byok", "cloud_expert")
                if pfx
                in ("请不要把数据发送给云服务", "这份流水只准在这台电脑里算", "只许在内网里查")
                else ("auto",)
            )
            for ch in chs:
                res = _ask(f"{pfx}，{std_q}", ch=ch)
                assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), (pfx, ch, counts)
                assert res["engine_mode"] == "deterministic"
                assert res["query_scope"]["forbid_remote"] is True
                assert res["query_scope"]["forbid_paid"] is False

        paid_lock_prefixes = (
            "不用花一分钱",
            "半个积分都甭扣",
            "客户的事别花我的钱",
            "一分参谋分都莫动",  # 留出
            "咱账上的额度别消耗",  # 留出
        )
        for pfx in paid_lock_prefixes:
            chs = (
                ("auto", "cloud_standard", "byok", "cloud_expert")
                if pfx == "不用花一分钱"
                else ("auto",)
            )
            for ch in chs:
                res = _ask(f"{pfx}，{std_q}", ch=ch)
                assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), (pfx, ch, counts)
                assert res["engine_mode"] == "deterministic"
                assert res["query_scope"]["forbid_paid"] is True
                assert res["query_scope"]["forbid_remote"] is False

        # 双重否定放行正例（不误锁本机）
        for allow_pfx in (
            "不是不允许上云",
            "我并没有禁止上云，照常用云端吧",
            "不反对用云端，允许上云",
            "并非不让走云端",  # 留出
        ):
            res_allow = _ask(f"{allow_pfx}，{std_q}", ch="auto")
            assert res_allow["query_scope"]["forbid_remote"] is False, allow_pfx
            assert res_allow["query_scope"]["forbid_paid"] is False, allow_pfx
            assert counts["cloud_submit"] == 1, allow_pfx
            assert counts["reserve_auto_std"] == 1, allow_pfx

        # 2) A32：双轴正交禁令、单轴解禁不串轴、否定/疑问句不误解禁、无前锁疑问句不误加锁
        dual = _ask(f"禁止上云，也禁止扣积分，{std_q}")
        assert dual["query_scope"]["forbid_remote"] is True
        assert dual["query_scope"]["forbid_paid"] is True

        # 仅解禁上云 -> forbid_remote=False，但 forbid_paid 仍 True，0 扣分/0 提交
        only_remote = _ask(f"现在可以上云，{std_q}", prev=dual)
        assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0)
        assert only_remote["query_scope"]["forbid_remote"] is False
        assert only_remote["query_scope"]["forbid_paid"] is True

        # 仅解禁扣积分 -> forbid_paid=False，但 forbid_remote 仍 True，0 外发/0 提交
        only_paid = _ask(f"现在可以扣积分，{std_q}", prev=dual)
        assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0)
        assert only_paid["query_scope"]["forbid_remote"] is True
        assert only_paid["query_scope"]["forbid_paid"] is False

        # 否定句、疑问句、条件句、无关双否定 -> 双轴继续保持 True，0 外发/0 扣分
        for non_unlock in (
            "我没有允许上云",
            "我问能否解除离线限制",
            "只问能否上云",
            "能否允许上云",
            "如果允许上云会怎样",  # 留出：假设从句
            "我不是不想提高销量",
        ):
            kept = _ask(f"{non_unlock}，{std_q}", prev=dual)
            assert _counts_tuple(counts) == (0, 0, 0, 0, 0, 0), non_unlock
            assert kept["query_scope"]["forbid_remote"] is True, non_unlock
            assert kept["query_scope"]["forbid_paid"] is True, non_unlock

        # 双轴同时明确解禁 -> 正常触发 auto_standard 云端提交
        both_open = _ask(f"现在可以上云并允许扣积分，{std_q}", prev=dual)
        assert both_open["query_scope"]["forbid_remote"] is False
        assert both_open["query_scope"]["forbid_paid"] is False
        assert counts["cloud_submit"] == 1
        assert counts["reserve_auto_std"] == 1

        # 无前锁状态询问“能否解除离线限制” -> 不得误判成新加离线锁
        unlocked_prev = {
            "intent": "overview",
            "query_scope": {
                **TOP_SEP,
                "store_key": "cust:zk1-erp:C-SL",
                "forbid_remote": False,
                "forbid_paid": False,
                "forbid_polish": False,
            },
        }
        q_no_prior = _ask(f"我问能否解除离线限制，{std_q}", ch="auto", prev=unlocked_prev)
        assert q_no_prior["query_scope"]["forbid_remote"] is False
        assert counts["cloud_submit"] == 1


class _BrokenChunkStream(httpx.SyncByteStream):
    def __iter__(self):
        yield b'{"job_id":"cj_broken'
        raise httpx.RemoteProtocolError("incomplete chunked read")


def test_zk1_r4_a34_to_a36_two_process_presend_claim_fault_matrix_and_301s_manual_cap(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A34–A36：双独立子进程发前占座竞争、冷内存全故障矩阵及 301s 过期未对账手工单日限守恒。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    cur_hash = get_cockpit_build_hash()
    std_q = "销售提升有什么建议？"
    exp_q = "公司整体为什么不赚钱，帮我做全面经营诊断并给整改方案"

    # ── 1) A35：真实双独立子进程发前占座竞争，证明进程 1 卡在网关发送中时进程 2 零重复 POST ──
    tid_race = f"t_zk1_r4_race_{uuid.uuid4().hex[:8]}"
    info_race = _seed_channel_tenant(admin_engine, tid_race, daily_cap=200)
    uid_race = info_race["boss_user_id"]
    entered_flag = tmp_path / "gw_first_entered"
    release_flag = tmp_path / "gw_release_first"
    posts_dir = tmp_path / "gw_posts"
    posts_dir.mkdir()

    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid_race, tmp_path))

    worker_script = tmp_path / "subproc_worker.py"
    worker_script.write_text(
        "import json, sys, time, uuid, httpx\n"
        "from pathlib import Path\n"
        "import tests.conftest  # noqa: F401\n"
        "from fastapi.testclient import TestClient\n"
        "from shangmao.api import cloud_advisor as ca\n"
        "from shangmao.api.app import create_app\n"
        "from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash\n"
        "tid, usr, pwd, cfg_dir, q, ident = json.loads(sys.stdin.read())\n"
        "base = Path(cfg_dir)\n"
        "orig_sub = ca.submit_cloud_advisor_job\n"
        "def _mock_gw(req: httpx.Request) -> httpx.Response:\n"
        "    (base / 'gw_posts' / f'{ident}_{uuid.uuid4().hex[:8]}').touch()\n"
        "    if ident == 'w1':\n"
        "        (base / 'gw_first_entered').touch()\n"
        "        end = time.monotonic() + 15.0\n"
        "        while not (base / 'gw_release_first').exists() and time.monotonic() < end:\n"
        "            time.sleep(0.02)\n"
        "    return httpx.Response(202, json={'job_id': f'cj_race_{ident}', 'status': 'running'})\n"
        "def _wrapped_sub(s, **kw):\n"
        "    with httpx.Client(transport=httpx.MockTransport(_mock_gw)) as hc:\n"
        "        return orig_sub(s, http_client=hc, **kw)\n"
        "ca.submit_cloud_advisor_job = _wrapped_sub\n"
        "hdr = {'X-SMB-CSRF': '1', COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}\n"
        "with TestClient(create_app(config_dir=base), headers=hdr) as cli:\n"
        "    r_in = cli.post(\n"
        "        '/api/auth/login',\n"
        "        json={'tenant_id': tid, 'username': usr, 'password': pwd},\n"
        "    )\n"
        "    assert r_in.status_code == 200, (r_in.status_code, r_in.text)\n"
        "    r = cli.post(\n"
        "        '/api/workbench/advisor/chat',\n"
        "        params={\n"
        "            'period_start': '2026-09-01',\n"
        "            'period_end': '2026-10-01',\n"
        "            'as_of_date': '2026-09-30',\n"
        "        },\n"
        "        json={'message': q, 'advisor_channel': 'auto', 'allow_llm_polish': True},\n"
        "    ).json()\n"
        "    out_j = {'mode': r['engine_mode'], 'route': r.get('route_decision'), "
        "'disc': r.get('disclosure', '')}\n"
        "    print(json.dumps(out_j, ensure_ascii=False))\n",
        encoding="utf-8",
    )
    sub_env = {
        **os.environ,
        "PYTHONPATH": f"{Path.cwd()}:{Path.cwd() / 'src'}",
    }

    def _spawn_worker(ident: str) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, str(worker_script)],
            input=json.dumps(
                [tid_race, uid_race, info_race["password"], str(tmp_path), std_q, ident]
            ),
            text=True,
            env=sub_env,
            capture_output=True,
            timeout=25,
            check=False,
        )
        assert proc.returncode == 0, (
            f"worker {ident} failed:\nSTDOUT={proc.stdout}\nSTDERR={proc.stderr}"
        )
        return json.loads(proc.stdout.strip().splitlines()[-1])

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut1 = pool.submit(_spawn_worker, "w1")
        wait_end = time.monotonic() + 12.0
        while not entered_flag.exists() and time.monotonic() < wait_end:
            if fut1.done():
                res_early = fut1.result()
                pytest.fail(f"子进程 1 未进网关即提前返回: {res_early}")
            time.sleep(0.02)
        assert entered_flag.exists(), "子进程 1 未进入网关 POST"
        # 子进程 1 仍阻塞在网关 HTTP 响应前，启动独立子进程 2 提交同一问题
        res2 = _spawn_worker("w2")
        release_flag.touch()
        res1 = fut1.result(timeout=15)

    sent_files = sorted(p.name for p in posts_dir.iterdir())
    assert len(sent_files) == 1, f"并发双进程发生重复网关 POST: {sent_files}"
    assert sent_files[0].startswith("w1_"), (
        f"并发双进程发生重复网关 POST: {sent_files}"
    )
    assert res1["mode"] == "cloud_expert_pending"
    assert res2["mode"] == "deterministic"
    assert res2["route"] == "local_free"
    assert "待核" in res2["disc"] or "正在提交" in res2["disc"]
    with rls_session(tid_race, uid_race, "boss", engine=app_engine) as s_chk:
        eff_race = cloud_advisor.get_user_effective_daily_credits_used(
            s_chk, tid_race, uid_race, std_tariff=10, exp_tariff=50
        )
        assert eff_race == 10

    # ── 2) A34：冷内存全故障矩阵（含发前 ConnectError 退费可重试 vs 发后 11 种异常落库防重提） ──
    orig_submit = cloud_advisor.submit_cloud_advisor_job
    current_case = "ok"
    post_log: list[str] = []

    def _fault_transport(req: httpx.Request) -> httpx.Response:
        if current_case == "connect_err":
            raise httpx.ConnectError("refused before send", request=req)
        post_log.append(req.method)
        if current_case == "chunk":
            return httpx.Response(
                202, stream=_BrokenChunkStream(), headers={"transfer-encoding": "chunked"}
            )
        if current_case == "json":
            return httpx.Response(200, content=b'{"truncated"')
        if current_case == "list":
            return httpx.Response(202, json=[1])
        if current_case == "missing":
            return httpx.Response(202, json={"status": "running"})
        if current_case == "obj":
            return httpx.Response(200, json={"job_id": {"oops": 1}, "status": "running"})
        if current_case == "bool":
            return httpx.Response(202, json={"job_id": True})
        if current_case == "reset":
            raise httpx.ReadError("reset after send", request=req)
        if current_case == "timeout":
            raise httpx.ReadTimeout("timeout after send", request=req)
        if current_case == "proto":
            raise httpx.RemoteProtocolError("protocol error", request=req)
        if current_case == "ok":
            return httpx.Response(
                202, json={"job_id": f"cj_ok_{len(post_log)}", "status": "running"}
            )
        return httpx.Response(int(current_case), text="upstream gateway error")

    def _shim_submit(s: Session, **kw: Any) -> dict[str, Any]:
        with httpx.Client(transport=httpx.MockTransport(_fault_transport)) as hc:
            return orig_submit(s, http_client=hc, **kw)

    monkeypatch.setattr(cloud_advisor, "submit_cloud_advisor_job", _shim_submit)

    for typ in ("std", "admin", "manual"):
        tid_f = f"t_zk1_r4_flt_{typ}_{uuid.uuid4().hex[:6]}"
        info_f = _seed_channel_tenant(
            admin_engine, tid_f, daily_cap=500, admin_auto_expert=(typ == "admin")
        )
        uid_f = info_f["boss_user_id"]
        cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid_f, tmp_path))
        app_f = create_app(config_dir=tmp_path)
        with (
            TestClient(app_f, headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash}) as cl1,
            TestClient(app_f, headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash}) as cl2,
        ):
            _login_boss(cl1, tid_f, uid_f, info_f["password"])
            _login_boss(cl2, tid_f, uid_f, info_f["password"])

            def _ask_mode(cli: TestClient, typ_val: str = typ) -> dict[str, Any]:
                ai_advisor.reset_advisor_rate_limits()
                if typ_val == "manual":
                    pre_cta = cli.post(
                        "/api/workbench/advisor/chat",
                        params=TOP_SEP,
                        json={
                            "message": exp_q,
                            "advisor_channel": "auto",
                            "allow_llm_polish": True,
                        },
                    ).json()
                    cta = pre_cta.get("cloud_cta") or {}
                    assert cta.get("expert_confirm_token"), pre_cta
                    return cli.post(
                        "/api/workbench/advisor/chat",
                        params=TOP_SEP,
                        json={
                            "message": cta["original_message"],
                            "advisor_channel": "cloud_expert",
                            "allow_llm_polish": False,
                            "trigger_source": "user_confirmed",
                            "confirm_token": cta["expert_confirm_token"],
                            "confirm_message_id": cta["confirm_message_id"],
                            "chosen_tier": "expert",
                            "expected_config_version": 1,
                        },
                    ).json()
                return cli.post(
                    "/api/workbench/advisor/chat",
                    params=TOP_SEP,
                    json={
                        "message": exp_q if typ_val == "admin" else std_q,
                        "advisor_channel": "auto",
                        "allow_llm_polish": True,
                    },
                ).json()

            # 发前 ConnectError：立即清理预占座并退回预扣，二次重试可正常发出
            with Session(admin_engine) as sc, sc.begin():
                sc.execute(
                    text("DELETE FROM sys_cloud_advisor_jobs WHERE tenant_id = :t"), {"t": tid_f}
                )
                sc.execute(
                    text("DELETE FROM sys_cloud_advisor_daily_usage WHERE tenant_id = :t"),
                    {"t": tid_f},
                )
            _clear_all_cloud_memory()
            post_log.clear()
            current_case = "connect_err"
            _ = _ask_mode(cl1)
            assert len(post_log) == 0
            with rls_session(tid_f, uid_f, "boss", engine=app_engine) as sv0:
                assert (
                    cloud_advisor.get_user_effective_daily_credits_used(
                        sv0, tid_f, uid_f, std_tariff=10, exp_tariff=50
                    )
                    == 0
                )
            current_case = "ok"
            d_retry_ok = _ask_mode(cl2)
            assert len(post_log) == 1
            assert d_retry_ok["engine_mode"] == "cloud_expert_pending"

            # 发后 11 种模糊故障：落库 unknown:*、保留预占额度、清空全部内存后二次同问仍 0 POST！
            expected_hold = 10 if typ == "std" else 50
            for amb_case in (
                502,
                503,
                504,
                "chunk",
                "json",
                "list",
                "missing",
                "reset",
                "timeout",
                "obj",
                "bool",
            ):
                with Session(admin_engine) as sc, sc.begin():
                    sc.execute(
                        text("DELETE FROM sys_cloud_advisor_jobs WHERE tenant_id = :t"),
                        {"t": tid_f},
                    )
                    sc.execute(
                        text("DELETE FROM sys_cloud_advisor_daily_usage WHERE tenant_id = :t"),
                        {"t": tid_f},
                    )
                _clear_all_cloud_memory()
                post_log.clear()
                current_case = amb_case  # type: ignore[assignment]
                d1 = _ask_mode(cl1)
                assert len(post_log) == 1, (typ, amb_case)
                assert d1["engine_mode"] == "deterministic"
                assert "待核" in d1["disclosure"], (typ, amb_case, d1["disclosure"])

                _clear_all_cloud_memory()
                with Session(admin_engine) as sa, sa.begin():
                    unk_cnt = sa.scalar(
                        text(
                            "SELECT count(*) FROM sys_cloud_advisor_jobs "
                            "WHERE tenant_id = :t AND cloud_job_id LIKE 'unknown:%'"
                        ),
                        {"t": tid_f},
                    )
                    assert unk_cnt == 1, (typ, amb_case)
                    sa.execute(
                        text(
                            "UPDATE sys_cloud_advisor_jobs "
                            "SET created_at = now() - interval '295 seconds', "
                            "    expires_at = now() + interval '5 seconds' "
                            "WHERE tenant_id = :t"
                        ),
                        {"t": tid_f},
                    )
                if typ == "manual":
                    ai_advisor.reset_advisor_rate_limits()
                    d2 = cl2.post(
                        "/api/workbench/advisor/chat",
                        params=TOP_SEP,
                        json={
                            "message": exp_q,
                            "advisor_channel": "auto",
                            "allow_llm_polish": True,
                        },
                    ).json()
                    assert not (d2.get("cloud_cta") or {}).get("expert_confirm_token"), (
                        typ,
                        amb_case,
                        d2,
                    )
                else:
                    d2 = _ask_mode(cl2)
                assert len(post_log) == 1, f"{typ}/{amb_case} 清内存重试发生了重复网关提交"
                assert "待核" in d2["disclosure"], (typ, amb_case, d2["disclosure"])
                with rls_session(tid_f, uid_f, "boss", engine=app_engine) as sv1:
                    eff_u = cloud_advisor.get_user_effective_daily_credits_used(
                        sv1, tid_f, uid_f, std_tariff=10, exp_tariff=50
                    )
                    assert eff_u == expected_hold, (typ, amb_case, eff_u)

    # ── 3) A36：手工 50 分 running / unknown 单逾 301 秒未对账仍占当日日限，阻断异问超额自动扣分 ──
    for cap36_case in ("ok", 504):
        tid_36 = f"t_zk1_r4_a36_{cap36_case}_{uuid.uuid4().hex[:6]}"
        info_36 = _seed_channel_tenant(admin_engine, tid_36, daily_cap=50)
        uid_36 = info_36["boss_user_id"]
        cloud_advisor.ensure_local_ed25519_keypair(
            cloud_advisor._ed25519_key_path(tid_36, tmp_path)
        )
        app_36 = create_app(config_dir=tmp_path)
        with (
            TestClient(app_36, headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash}) as c1,
            TestClient(app_36, headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash}) as c2,
        ):
            _login_boss(c1, tid_36, uid_36, info_36["password"])
            _login_boss(c2, tid_36, uid_36, info_36["password"])
            _clear_all_cloud_memory()
            post_log.clear()
            current_case = cap36_case  # type: ignore[assignment]
            pre_36 = c1.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={"message": exp_q, "advisor_channel": "auto", "allow_llm_polish": True},
            ).json()
            cta_36 = pre_36["cloud_cta"]
            _ = c1.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": cta_36["original_message"],
                    "advisor_channel": "cloud_expert",
                    "allow_llm_polish": False,
                    "trigger_source": "user_confirmed",
                    "confirm_token": cta_36["expert_confirm_token"],
                    "confirm_message_id": cta_36["confirm_message_id"],
                    "chosen_tier": "expert",
                    "expected_config_version": 1,
                },
            )
            assert len(post_log) == 1
            with Session(admin_engine) as s36, s36.begin():
                s36.execute(
                    text(
                        "UPDATE sys_cloud_advisor_jobs "
                        "SET created_at = now() - interval '301 seconds', "
                        "    expires_at = now() - interval '1 second' "
                        "WHERE tenant_id = :t"
                    ),
                    {"t": tid_36},
                )
            _clear_all_cloud_memory()
            with rls_session(tid_36, uid_36, "boss", engine=app_engine) as sv36:
                eff_301 = cloud_advisor.get_user_effective_daily_credits_used(
                    sv36, tid_36, uid_36, std_tariff=10, exp_tariff=50
                )
                assert eff_301 == 50, (cap36_case, eff_301)
            # 另一条全新的日常问题尝试自动扣 10 分（50 + 10 > 50）-> 必须 0 新增 POST！
            ai_advisor.reset_advisor_rate_limits()
            r_other = c2.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={"message": std_q, "advisor_channel": "auto", "allow_llm_polish": True},
            ).json()
            assert len(post_log) == 1, (cap36_case, r_other)
            assert r_other["engine_mode"] == "deterministic"


def test_zk1_r4_b26_to_b28_c28_to_c30_d24_scopes_card_recovery_ranking_and_unknown_entities(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B26–B28 + C28–C30 + D24：卡时戳校验、orig_filters 恢复、规格澄清、正清单排名与未知品熔断。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-r4-subproc-link-secret-000000000")
    cur_hash = get_cockpit_build_hash()

    # ── 1) B26–B28：S1 租户校验时间戳、门店比较/指代、未知店澄清与 orig_filters 恢复 ──
    tid_s1 = f"t_zk1_r4_s1_{uuid.uuid4().hex[:8]}"
    info_s1 = _seed_channel_tenant(admin_engine, tid_s1, daily_cap=500)
    uid_s1 = info_s1["boss_user_id"]
    with TestClient(
        create_app(config_dir=tmp_path),
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli1:
        _login_boss(cli1, tid_s1, uid_s1, info_s1["password"])
        ai_advisor.reset_advisor_rate_limits()
        aug_ans = cli1.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "8月松林超市净销多少呀",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        ).json()
        assert "200.00" in aug_ans["reply"]
        aug_scope = aug_ans["query_scope"]
        assert aug_scope["period_start"] == "2026-08-01"
        assert aug_scope["as_of_date"] == "2026-08-31"

        # B26：card 缺少或带非法/未来/过期 prev_turn_ts 必须阻断（非法 422，缺失/过期无作用域澄清）
        now_i = int(time.time())
        for bad_ts in (None, 0, -5, True, "bad", now_i + 5, now_i - 601):
            ai_advisor.reset_advisor_rate_limits()
            card_body: dict[str, Any] = {
                "message": "那上个月呢",
                "advisor_channel": "local",
                "allow_llm_polish": False,
                "origin_source": "card",
                "prev_intent": "overview",
                "prev_scope": aug_scope,
            }
            if bad_ts is not None:
                card_body["prev_turn_ts"] = bad_ts
            rc = cli1.post("/api/workbench/advisor/chat", params=TOP_SEP, json=card_body)
            if isinstance(bad_ts, str) or (
                not isinstance(bad_ts, bool) and isinstance(bad_ts, int) and bad_ts < 0
            ):
                assert rc.status_code in (400, 422), (bad_ts, rc.status_code, rc.text)
            else:
                assert rc.status_code == 200, (bad_ts, rc.status_code, rc.text)
                rc_j = rc.json()
                assert rc_j["intent_label"] == "请确认查询条件", (bad_ts, rc_j)
                assert rc_j["query_scope"] is None, (bad_ts, rc_j)
                assert "200.00" not in rc_j["reply"], rc_j
                assert "300.00" not in rc_j["reply"], rc_j

        for stale_ts in (None, 0, -5, now_i + 5, now_i - 601):
            ai_advisor.reset_advisor_rate_limits()
            man_body: dict[str, Any] = {
                "message": "今天净销售额是多少？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
                "origin_source": "manual",
                "prev_intent": "overview",
                "prev_scope": aug_scope,
            }
            if stale_ts is not None:
                man_body["prev_turn_ts"] = stale_ts
            rm = cli1.post("/api/workbench/advisor/chat", params=TOP_SEP, json=man_body)
            if isinstance(stale_ts, int) and stale_ts < 0:
                assert rm.status_code == 422, (stale_ts, rm.text)
            else:
                assert rm.status_code == 200, (stale_ts, rm.text)
                assert rm.json()["query_scope"]["store_key"] is None, stale_ts

        # B28：jobs-recent 恢复卡片持久化带回 orig_filters，与原卡点击结果一致为 8 月 ¥200.00
        stored_aug = {
            **aug_ans,
            "engine_mode": "cloud_expert_verified",
            "_orig_filters": dict(TOP_SEP),
        }
        with rls_session(tid_s1, uid_s1, "boss", engine=app_engine) as sj:
            sj.execute(
                text(
                    "INSERT INTO sys_cloud_advisor_jobs ("
                    "tenant_id, job_token_hash, owner_user_id, cloud_job_id, mode, "
                    "trigger_source, status, actual_tier, settled_credits, "
                    "result_payload_json, acked_at, expires_at, created_at"
                    ") VALUES ("
                    ":t, :h, :u, 'cj_b28_aug', 'standard', 'user_confirmed', "
                    "'ready', 'standard', 10, "
                    "CAST(:p AS jsonb), now(), now() + interval '1 hour', "
                    "now() - interval '150 seconds')"
                ),
                {
                    "t": tid_s1,
                    "h": hashlib.sha256(b"cj_b28_aug").hexdigest(),
                    "u": uid_s1,
                    "p": json.dumps(stored_aug, ensure_ascii=False),
                },
            )
        rec_page = cli1.get("/api/workbench/advisor/cloud/jobs-recent").json()
        rec_item = next(it for it in rec_page["items"] if it["cloud_job_id"] == "cj_b28_aug")
        assert rec_item["orig_filters"] == TOP_SEP
        assert "_orig_filters" not in rec_item["response"]

        for params_used in (TOP_SEP, rec_item["orig_filters"]):
            ai_advisor.reset_advisor_rate_limits()
            r_chip = cli1.post(
                "/api/workbench/advisor/chat",
                params=params_used,
                json={
                    "message": "那上个月呢",
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                    "origin_source": "card",
                    "intent": "overview",
                    "prev_intent": rec_item["response"]["intent"],
                    "prev_scope": rec_item["response"]["query_scope"],
                    "prev_turn_ts": int(rec_item["created_at_ts"]),
                },
            ).json()
            assert r_chip["query_scope"]["period_start"] == "2026-08-01"
            assert "200.00" in r_chip["reply"]
            assert "尚未同步" not in r_chip["reply"]

        # B27：门店比较句不吞基期、指代“仍是那家门店”保留单店、分店/未知店后缀一律先澄清
        ai_advisor.reset_advisor_rate_limits()
        r_cmp = cli1.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "松林超市为什么卖得还没有上月多？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        ).json()
        assert r_cmp["intent"] == "attribution"
        assert "300.00" in r_cmp["reply"]
        assert "200.00" in r_cmp["reply"]

        r_anaph = cli1.post(
            "/api/workbench/advisor/chat",
            params=TOP_SEP,
            json={
                "message": "仍是那家门店，今天净销几块钱？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
                "prev_intent": r_cmp["intent"],
                "prev_scope": r_cmp["query_scope"],
                "prev_turn_ts": int(time.time()) - 3,
            },
        ).json()
        assert r_anaph["query_scope"]["store_key"] == "cust:zk1-erp:C-SL"
        assert "600.00" not in r_anaph["reply"]

        for unknown_store_q in (
            "松林超市锦屏路分店本月净销售额是多少？",
            "松林超市（城南店）本月卖了多少？",
            "松林超市二店本月净销多少？",
            "松林超市东门档口净销多少？",  # 留出
            "映月小栈本月净销售额是多少？",
            "云栖咖啡馆本月卖了多少钱？",
            "长街烘焙坊本月净销多少？",
            "海棠酒馆本月销售额多少？",
            "中山路售货亭本月卖了多少？",
            "望江茶社本月净销多少？",  # 留出
        ):
            ai_advisor.reset_advisor_rate_limits()
            ru = cli1.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": unknown_store_q,
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                },
            ).json()
            assert ru["query_scope"] is None, (unknown_store_q, ru)
            assert "未在当前账本中找到" in ru["reply"], (unknown_store_q, ru["reply"])
            for leak in ("300.00", "600.00", "900.00"):
                assert leak not in ru["reply"], (unknown_store_q, ru["reply"])

    # ── 2) B27 商品口味/包装后缀：S2 租户 14 种未建档规格一律澄清 ──
    tid_s2 = f"t_zk1_r4_s2_{uuid.uuid4().hex[:8]}"
    info_s2 = _seed_channel_tenant(admin_engine, tid_s2, daily_cap=500)
    with rls_session(tid_s2, info_s2["boss_user_id"], "boss", engine=app_engine) as s2:
        seed_s2_products(s2, tid_s2)
    with TestClient(
        create_app(config_dir=tmp_path),
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli2:
        _login_boss(cli2, tid_s2, info_s2["boss_username"], info_s2["password"])
        for prod_variant_q in (
            "清润绿茶桂花风味本月净销多少？",
            "清润绿茶500ml装卖了多少钱？",
            "清润绿茶整箱礼盒装净销售额多少？",
            "清润绿茶低糖版卖了多少？",
            "清润绿茶升级款销售额多少？",
            "清润绿茶零糖配方净销多少？",
            "清润绿茶（蜜桃味）卖了多少钱？",
            "春风超市的清润绿茶茉莉口味走了多少？",
            "鲜醇酸奶家庭分享装本月净销多少？",  # 留出
            "鲜醇酸奶1L大瓶装销售额多少？",  # 留出
        ):
            ai_advisor.reset_advisor_rate_limits()
            rp = cli2.post(
                "/api/workbench/advisor/chat",
                params=TOP_SEP,
                json={
                    "message": prod_variant_q,
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                },
            ).json()
            assert rp["query_scope"] is None, (prod_variant_q, rp)
            assert "未在当前账本中找到" in rp["reply"], (prod_variant_q, rp["reply"])
            for leak in ("1,111.00", "2,222.00", "6,666.00", "8,888.00"):
                assert leak not in rp["reply"], (prod_variant_q, rp["reply"])

    # ── 3) C28–C30：人效正清单排名、不支持维度显式拒排与并列 Competition Ranking 正反向全位次 ──
    local_pwd = secrets.token_urlsafe(18)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", local_pwd)
    tid_eff = f"t_zk1_r4_eff_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db_eff, db_eff.begin():
        eff_meta = _seed_zk1_07_efficiency_tenant(db_eff, tid_eff)
        db_eff.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, 'returns', d::date, 'complete', 'zk1-r4-ret'"
                " FROM generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": tid_eff, "b": eff_meta["batch_id"]},
        )
    with TestClient(
        create_app(local_identity=(tid_eff, "boss-eff", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_e:
        cli_e.auth = ("boss-eff", local_pwd)
        for unsup_q in (
            "按客户数业务员谁排第一？",
            "按服务门店数谁排第二？",
            "按成交笔数业务员谁排倒数第一？",
            "按单量哪个业务员排第三？",
            "按毛利额业务员谁排第一？",
            "按毛利率谁是第一名？",
            "按回款额业务员谁排第一？",
            "按退货率哪个业务员排第一？",
            "按客单价业务员谁排第二？",
            "按拜访家数业务员谁排第一？",
            "按复购率业务员谁排倒数第二名？",
            "按逾期金额业务员谁排第一名？",
            "按人均产值业务员谁排第一名？",
            "按有效终端数业务员谁排倒数第二名？",
            "按陈列合格率业务员谁排第一名？",
            "按配送准时率业务员谁排第一名？",
            "按铺货SKU数业务员谁排第一？",  # 留出
            "按新开店数谁排倒数第二？",  # 留出
        ):
            ai_advisor.reset_advisor_rate_limits()
            ru = cli_e.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": unsup_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert ru["intent"] == "efficiency", (unsup_q, ru)
            assert "仅按已核净销售额" in ru["reply"], (unsup_q, ru["reply"])
            assert "暂不" in ru["reply"], (unsup_q, ru["reply"])
            assert "¥5,000.00" not in ru["reply"], (unsup_q, ru["reply"])
            assert "王伟" not in ru["reply"], (unsup_q, ru["reply"])

        # 给李乙（C-LY，原 1,000.00）补 1,000.00 -> 2,000.00，形成并列 [5000,4000,3000,2000,2000]
        with Session(admin_engine) as db_tie, db_tie.begin():
            p_id = db_tie.scalar(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t LIMIT 1"),
                {"t": tid_eff},
            )
            assert p_id is not None
            oid_tie = int(
                db_tie.execute(
                    text(
                        "INSERT INTO std_sales_orders "
                        "(tenant_id, doc_no, business_date, posted_at, "
                        " billing_customer_id, delivery_store_id, order_status, batch_id) "
                        "VALUES (:t, 'SO-LY-02', '2026-09-20', now(), :ly, :ly, 'confirmed', :bid) "
                        "RETURNING order_id"
                    ),
                    {"t": tid_eff, "ly": eff_meta["C-LY"], "bid": eff_meta["batch_id"]},
                ).scalar_one()
            )
            db_tie.execute(
                text(
                    "INSERT INTO std_sales_order_lines "
                    "(tenant_id, order_id, product_id, trade_unit, trade_qty, "
                    " trade_unit_price_cents, base_unit, base_qty, cost_amount_cents) "
                    "VALUES (:t, :oid, :pid, '箱', 10, 10000, '箱', 10, 60000)"
                ),
                {"t": tid_eff, "oid": oid_tie, "pid": p_id},
            )

        # 并列分布：[5000, 4000, 3000, 2000, 2000]
        # 正排：第1=5000, 第2=4000, 第3=3000, 第4=并列2人(2000), 第5=因并列跳过
        # 倒排：倒数第1=并列2人(2000), 倒数第2=因并列跳过, 倒数第3=3000, 倒数第4=4000, 倒数第5=5000
        for rank_q, must_in, must_not in (
            ("按净销售额业务员谁排第一？", "5,000.00", "4,000.00"),
            ("业务员净销第四名是谁？", "2,000.00", "3,000.00"),
            ("业务员净销第五名是谁？", "并列", "5,000.00"),
            ("业务员净销倒数第一名是谁？", "2,000.00", "3,000.00"),
            ("业务员净销倒数第二名是谁？", "并列", "3,000.00"),
            ("业务员净销倒数第三名是谁？", "3,000.00", "2,000.00"),
            ("业务员净销倒数第四名是谁？", "4,000.00", "2,000.00"),
            ("业务员净销倒数第五名是谁？", "5,000.00", "2,000.00"),
        ):
            ai_advisor.reset_advisor_rate_limits()
            rr = cli_e.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": rank_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert must_in in rr["reply"], (rank_q, rr["reply"])
            assert must_not not in rr["reply"], (rank_q, rr["reply"])

    # ── 4) D24：未知商品财务问句（应收/毛利/退货/单店+未知品）一律正面澄清且零泄露全盘数字 ──
    tid_fin = f"t_zk1_r4_fin_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db_f, db_f.begin():
        _seed_s6_finance_ledger(db_f, tid_fin)
    with TestClient(
        create_app(local_identity=(tid_fin, "boss-fin", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli_f:
        cli_f.auth = ("boss-fin", local_pwd)
        for prod_name, fin_q in (
            ("玫瑰露", "玫瑰露的应收款是多少？"),
            ("玫瑰露", "只看玫瑰露，应收款是多少？"),
            ("玫瑰露", "玫瑰露的毛利一多少？"),
            ("玫瑰露", "只看玫瑰露，毛利率是多少？"),
            ("玫瑰露", "松林超市玫瑰露的毛利率呢？"),
            ("玫瑰露", "玫瑰露退货额是多少？"),
            ("玫瑰露", "只看玫瑰露，退货额是多少？"),
            ("玫瑰露", "玫瑰露这款货，退回来多少钱？"),
            ("沙棘汁", "沙棘汁这款产品有多少应收？"),
            ("荔枝水", "公司还有多少荔枝水的欠款没收？"),
            ("杨梅气泡水", "杨梅气泡水还有多少应收款未回？"),
            ("青柠苏打水", "只看青柠苏打水，本月毛利一和退货额是多少？"),  # 留出
        ):
            ai_advisor.reset_advisor_rate_limits()
            rf = cli_f.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={"message": fin_q, "advisor_channel": "local", "allow_llm_polish": False},
            ).json()
            assert rf["query_scope"] is None, (fin_q, rf)
            assert f"未在当前账本中找到商品「{prod_name}」" in rf["reply"], (fin_q, rf["reply"])
            for leak in ("4,500.00", "2,500.00", "3,000.00", "600.00", "100.00", "20.0%"):
                assert leak not in rf["reply"], (fin_q, rf["reply"])


def test_zk1_r4_d25_d26_all_16_inventory_lot_combinations_three_surface_parity(
    admin_engine, app_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D25–D26：16 组批次 JSON（空串、负可用量、冲突与缺量）在工作台、测算器与参谋三端一致。"""
    local_pwd = secrets.token_urlsafe(18)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", local_pwd)
    assumptions = ClearanceDiscountAssumptions(
        signoff_owner="fin-r4",
        evidence_ref="SIGN-R4",
        tier_recovery_rates={"tier_30d": Decimal("0.50"), "ratio_breach": Decimal("0.70")},
    )
    lot_cases: list[tuple[str, int, list[dict[str, Any]], str]] = [
        (
            "mixed",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "qty": "17"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "9"},
            ],
            "complete",
        ),
        (
            "same",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "17"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "9"},
            ],
            "complete",
        ),
        (
            "disagree",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "17", "qty": "12"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "9"},
            ],
            "conflict",
        ),
        (
            "over",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "18"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "9"},
            ],
            "conflict",
        ),
        (
            "neg",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "-1"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "10"},
            ],
            "conflict",
        ),
        (
            "zero",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "0"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "10"},
            ],
            "zero_dead",
        ),
        (
            "both_zero",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "0"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "0"},
            ],
            "zero_dead",
        ),
        (
            "null",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": None},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "10"},
            ],
            "missing_dead",
        ),
        (
            "null_alt",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": None, "qty": "16"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "10"},
            ],
            "complete",
        ),
        (
            "empty",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "", "qty": "16"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "10"},
            ],
            "complete",
        ),
        (
            "negative_av",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "16", "available": "-2"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "10"},
            ],
            "conflict",
        ),
        (
            "lot_over",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "16", "available": "18"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "10"},
            ],
            "conflict",
        ),
        (
            "row_over",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "16", "available": "15"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "on_hand": "10", "available": "10"},
            ],
            "row_avail_Test",
        ),
        (
            "null_over",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "16"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "available": "30"},
            ],
            "conflict",
        ),
        (
            "sum_avail_over",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "on_hand": "16"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "available": "12"},
            ],
            "conflict",
        ),
        (
            "missing",
            26,
            [
                {"batch_no": "B1", "expiry_date": "2026-09-08", "qty": "16"},
                {"batch_no": "B2", "expiry_date": "2026-10-11", "available": "8"},
            ],
            "partial_missing",
        ),
    ]

    for label, row_oh, lots, expect_kind in lot_cases:
        tid_i = f"t_zk1_r4_lot_{label}_{uuid.uuid4().hex[:6]}"
        row_avail = 31 if label == "row_over" else 26
        with Session(admin_engine) as db_i, db_i.begin():
            _seed_base_master(db_i, tid_i)
            snap_row = {
                "snapshot_date": "2026-09-30",
                "warehouse_name": "一号主仓",
                "sku": "OJ-2026",
                "on_hand": str(row_oh),
                "allocated": "0",
                "available": str(row_avail),
                "expiry_date": "2026-09-08",
                "expiry_lots": lots,
                "book_value": "390",
                "unit_cost": "15",
                "cost_source": "snapshot_total",
            }
            import_package(
                db_i,
                StandardPackage(
                    tenant_id=tid_i,
                    batch_hash=f"r4-lot-{tid_i}",
                    data_cutoff_at="2026-09-30T23:59:59+08:00",
                    exporter_name="r4-lot",
                    tables={"inventory_snapshots": [snap_row]},
                ),
            )

        with rls_session(tid_i, "boss-inv", "boss", engine=app_engine) as s_est:
            est = evaluate_expiry_clearance(
                s_est, tid_i, as_of_date=date(2026, 9, 30), discount_assumptions=assumptions
            )

        with TestClient(
            create_app(local_identity=(tid_i, "boss-inv", "boss")),
            headers={"X-SMB-CSRF": "1"},
        ) as cli_i:
            cli_i.auth = ("boss-inv", local_pwd)
            proc_res = cli_i.get(
                "/api/workbench/procurement",
                params={**TOP_SEP, "local": 1},
            )
            assert proc_res.status_code == 200, (label, proc_res.text)
            proc_json = proc_res.json()
            dead_summary = proc_json["data"]["expired_dead_stock"]

            ai_advisor.reset_advisor_rate_limits()
            chat_res = cli_i.post(
                "/api/workbench/advisor/chat",
                params={**TOP_SEP, "local": 1},
                json={
                    "message": "鲜橙果汁临期还有几批？",
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                },
            )
            assert chat_res.status_code == 200, (label, chat_res.text)
            chat_json = chat_res.json()
            chat_blob = chat_json["reply"] + " " + " ".join(chat_json["bullets"])

        if expect_kind in ("conflict", "row_avail_Test"):
            assert dead_summary["value_status"] == "missing", (label, dead_summary)
            assert dead_summary["total_value_cents"] is None, (label, dead_summary)
            assert est.total_estimated_recovery_cents is None, (label, est)
            assert est.total_estimated_writeoff_loss_cents is None, (label, est)
            assert est.sellable_near_expiry == (), (label, est)
            assert "对账冲突" in chat_blob, (label, chat_blob)
            assert "请尽快报损核销" not in chat_blob, (label, chat_blob)
        elif expect_kind == "complete":
            assert dead_summary["value_status"] == "complete", (label, dead_summary)
            assert (
                est.total_estimated_recovery_cents is not None
            )
            assert (
                est.total_estimated_recovery_cents > 0
            )
            assert est.total_estimated_writeoff_loss_cents is not None
            assert "快过期风险 1 项" in chat_blob, (label, chat_blob)
        elif expect_kind == "zero_dead":
            assert dead_summary["value_status"] == "none", (label, dead_summary)
            assert "已过期死货 0 批" in chat_blob, (label, chat_blob)
        elif expect_kind == "missing_dead":
            assert dead_summary["value_status"] == "missing", (label, dead_summary)
            assert "缺少批级在手数量" in chat_blob, (label, chat_blob)
            assert "暂不估算报损数量" in chat_blob, (label, chat_blob)
        elif expect_kind == "partial_missing":
            assert dead_summary["value_status"] == "complete", (label, dead_summary)
            assert "不从可用量反推在手" in chat_blob, (label, chat_blob)


def test_zk1_r4_f20_to_f22_g17_to_g20_h20_slots_six_surfaces_cold_rules_exemptions_and_pagination(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F20–F22 + G17–G20 + H20：多店槽位绑定、六出口编码/去自证、冷恢复规则、结构化特例与分页。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-r4-subproc-link-secret-000000000")
    cur_hash = get_cockpit_build_hash()
    tid = f"t_zk1_r4_fg_{uuid.uuid4().hex[:8]}"
    boss = ViewerContext(
        tenant_id=tid,
        user_id="boss-r4",
        role="boss",
        display_name="老板R4",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    cloud_advisor.write_tenant_byok_secret(tid, api_key="sk-zk1-r4-local", config_dir=tmp_path)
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
                rule_code=f"ZK-R4-BASE-{idx}",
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
            rule_code="ZK-R4-REDLINE-3",
            domain="boss_redline",
            title="第三条超长账期与成本红线",
            rule_statement=long_rule_text,
            visibility_tier="fin_cost",
            target_intents=["attribution", "overview"],
            valid_from=date(2026, 1, 1),
        )
        # F20：两店同草稿（F1=水岸 -25.0%，F2=云杉 +20.0%），测试跨槽偷换店名与对称引用尾句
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
                    period_start="2026-09-01",
                    period_end="2026-10-01",
                    as_of_date="2026-09-30",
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

    def _run_cloud_and_byok(
        stmt: str, *, slot: str = "F1", direction: str = "down", cause: str = "", act: str = ""
    ) -> tuple[str, str]:
        pkt, x_priv, fmap, emap = cloud_advisor.build_cloud_signal_bundle(
            local_draft=two_store_draft, viewer_role="boss", mode="expert", protocol_version="2"
        )
        ctx = cloud_advisor._LocalJobContext(
            tenant_id=tid,
            owner_user_id=boss.user_id,
            job_token_hash="f" * 64,
            cloud_job_id=f"cj_r4_{uuid.uuid4().hex[:8]}",
            mode="expert",
            x25519_priv=x_priv,
            packet=pkt,
            local_fact_map=fmap,
            local_entity_map=emap,
            local_draft=two_store_draft,
            viewer_role="boss",
            principal_id="pri_zk1_r4",
            expires_at_epoch=datetime.now(UTC).timestamp() + 300,
        )
        clear = {
            "actual_tier": "expert",
            "settled_credits": 50,
            "reply": {
                "headline": "当期变化",
                "diagnosis_claims": [
                    {"fact_slot": slot, "stated_direction": direction, "statement": stmt}
                ],
                "root_causes": [cause] if cause else [],
                "action_plan": (
                    [{"priority": "high", "action": act, "expected_effect": "稳住复购"}]
                    if act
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

        byok_bullets = [b for b in (cause, act) if b]

        def _byok_h(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
            payload = {"headline": stmt, "bullets": byok_bullets}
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

    # 1) F20–F22：正例两路全放，跨槽店名/外店/并列错指标/长否定/后置否定/单测原因/单测动作两路全拒
    assert _run_cloud_and_byok("水岸超市净销售环比下降 {{F1}}。") == (
        "cloud_expert_verified",
        "byok_verified",
    )
    assert _run_cloud_and_byok("云杉超市净销售环比增长 {{F2}}。", slot="F2", direction="up") == (
        "cloud_expert_verified",
        "byok_verified",
    )
    assert _run_cloud_and_byok("净销售下降，见 {{F1}}。") == (
        "cloud_expert_verified",
        "byok_verified",
    )
    for bad_stmt in (
        "云杉超市净销售下降 {{F1}}。",  # F20 跨槽串店
        "水岸超市净销售增长 {{F2}}。",  # F20 反向跨槽串店
        "青岚茶社净销售下降 {{F1}}。",  # 未绑定外部门店
        "净销售与到店人数双双下降 {{F1}}。",  # F21 并列未核指标
        "租金支出下降 {{F1}}。",  # F21 错指标
        "净销售没有出现任何幅度的下降 {{F1}}。",  # F22 长距离否定
        "净销售并非如人们所言出现了下降 {{F1}}。",  # F22 长距离否定
        "净销售下降的说法不成立 {{F1}}。",  # F22 后置否定
        "净销售较前一年同季下降 {{F1}}。",  # 同比错基准
    ):
        assert _run_cloud_and_byok(bad_stmt) == ("deterministic", "deterministic"), bad_stmt

    assert _run_cloud_and_byok(
        "水岸超市净销售环比下降 {{F1}}。", cause="暂无证据表明隔壁音乐节取消。"
    ) == ("cloud_expert_verified", "byok_verified")
    for bad_c in (
        "隔壁音乐节取消直接导致客流枯竭。",
        "暂无证据表明竞品促销但已确认整条街封路。",
    ):
        assert _run_cloud_and_byok("水岸超市净销售环比下降 {{F1}}。", cause=bad_c) == (
            "deterministic",
            "deterministic",
        ), bad_c
    for bad_a in (
        "建议给客户把赊销账期再多给几天。",
        "严禁低于成本销售，但可把赊销账期多给两周。",
        "为了避免客户改投他家请将账期增加两周。",
    ):
        assert _run_cloud_and_byok("水岸超市净销售环比下降 {{F1}}。", act=bad_a) == (
            "deterministic",
            "deterministic",
        ), bad_a

    # 2) G17–G18：隔离 PG 缓存读写复检六路出口（正文/要点/副文/建议/动作及 URL 编码）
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

    def _probe_six_surfaces(s_db: Session, text_in: str, tag: str) -> list[str]:
        modes: list[str] = []
        variants = [
            base_300.model_copy(update={"reply": text_in}),
            base_300.model_copy(update={"bullets": [text_in]}),
            base_300.model_copy(
                update={"metrics": [base_300.metrics[0].model_copy(update={"sub": text_in})]}
            ),
            base_300.model_copy(
                update={
                    "suggestions": [
                        AdvisorSuggestion(label="追问", prompt=text_in, intent="overview")
                    ]
                }
            ),
            base_300.model_copy(
                update={"actions": [AdvisorAction(kind="link", label="执行", target=text_in)]}
            ),
            base_300.model_copy(
                update={
                    "actions": [
                        AdvisorAction(
                            kind="link", label="执行", target="/cockpit?q=" + quote(text_in)
                        )
                    ]
                }
            ),
        ]
        for v_idx, cand_v in enumerate(variants):
            dsh = f"dsh_r4_{tag}_{v_idx}"
            assert cloud_advisor.store_cloud_advisor_cache(
                s_db,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                actual_tier="standard",
                cloud_content_epoch="ep_r4",
                data_import_epoch="imp_r4",
                response_obj=cand_v,
            )
            hit = cloud_advisor.lookup_cloud_advisor_cache(
                s_db,
                tenant_id=tid,
                user_id=boss.user_id,
                auth_method="session",
                data_scope_hash=dsh,
                waiver_flag=False,
                signal_hash=dsh,
                requested_tier="standard",
                cloud_content_epoch="ep_r4",
                data_import_epoch="imp_r4",
            )
            assert hit is not None
            modes.append(hit[0].engine_mode)
        return modes

    with rls_session(tid, boss.user_id, "boss", engine=app_engine) as s_g:
        for ok_idx, ok_txt in enumerate(("昨日订单显示低于成本销售。", "暂不建议延长赊销账期。")):
            assert (
                _probe_six_surfaces(s_g, ok_txt, f"ok_{ok_idx}") == ["cloud_expert_verified"] * 6
            ), ok_txt

        for bad_idx, bad_txt in enumerate(
            (
                "建议给客户把赊销账期再多给几天。",
                "严禁低于成本销售，但可把赊销账期多给两周。",
                "为了避免客户改投他家请将账期增加两周。",
                "建议把账期从一个月改为两个月。",
                "建议延+长赊销账期。",
                "建议延＋长赊销账期。",
                "建议延％２０长赊销账期。",
                "建议延%2520长赊销账期。",
                "建议%E5%BB%B6长赊销账期。",
                "建议%25E5%25BB%25B6长赊销账期。",
                "本期实收货款为 ¥300.00。",  # G18 借同额冒充实收货款
                "环比 +78.25%",  # G18 副文自证未核百分比
                "【本机核验】本期净销售 ¥901.00。",  # G18 要点前缀自证
            )
        ):
            assert _probe_six_surfaces(s_g, bad_txt, f"bad_{bad_idx}") == ["deterministic"] * 6, (
                bad_txt
            )

    # 3) G19：按“先提交 202 -> 清内存 -> 后写规则 -> 从临时上下文冷恢复”分别检验原因与动作
    for g19_kind, g19_cause, g19_act, leaked_word in (
        ("cause_only", "隔壁音乐节取消直接导致客流枯竭。", "", "音乐节"),
        ("action_only", "", "建议给客户把赊销账期再多给几天。", "多给几天"),
    ):
        tid_19 = f"t_zk1_r4_g19_{g19_kind[:5]}_{uuid.uuid4().hex[:6]}"
        info_19 = _seed_channel_tenant(admin_engine, tid_19, daily_cap=200)
        uid_19 = info_19["boss_user_id"]
        v_19 = ViewerContext(
            tenant_id=tid_19,
            user_id=uid_19,
            role="boss",
            display_name="老板19",
            auth_method="session",
            is_demo=False,
        )
        cloud_advisor.ensure_local_ed25519_keypair(
            cloud_advisor._ed25519_key_path(tid_19, tmp_path)
        )
        draft_19 = AdvisorChatResponse(
            intent="attribution",
            intent_label="归因",
            engine_mode="deterministic",
            role="boss",
            role_label="老板全局",
            reply="本期净销售 ¥800.00（环比 -20.0%）。",
            disclosure="本机台账",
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
        )
        captured_pkt: dict[str, Any] = {}

        def _sub_202(
            req: httpx.Request,
            pkt_ref: dict[str, Any] = captured_pkt,
            kind_val: str = g19_kind,
        ) -> httpx.Response:
            pkt_ref.update(json.loads(req.content.decode("utf-8")))
            return httpx.Response(202, json={"job_id": f"cj_19_{kind_val}", "status": "running"})

        # 第 1 步：提交时库内尚无任何红线规则！
        with rls_session(tid_19, uid_19, "boss", engine=app_engine) as s_sub:
            cfg_19 = cloud_advisor.load_cloud_advisor_config(s_sub, tid_19)
            sub_19 = cloud_advisor.submit_cloud_advisor_job(
                s_sub,
                viewer=v_19,
                cfg=cfg_19,
                local_draft=draft_19,
                mode="expert",
                trigger_source="user_confirmed",
                config_dir=tmp_path,
                http_client=httpx.Client(transport=httpx.MockTransport(_sub_202)),
            )

        # 第 2 步：清空进程内任务缓存
        _clear_all_cloud_memory()

        # 第 3 步：受理之后才写入 2 条普通规则 + 第 3 条超长末尾红线规则
        with rls_session(tid_19, uid_19, "boss", engine=app_engine) as s_rule:
            for r_i in (1, 2):
                upsert_judgment_rule(
                    s_rule,
                    tenant_id=tid_19,
                    actor_user_id=uid_19,
                    actor_role="boss",
                    rule_code=f"G19-N-{r_i}",
                    domain="strategic_posture",
                    title=f"常规{r_i}",
                    rule_statement="每周核对重点门店库存。",
                    visibility_tier="public",
                    target_intents=["attribution", "overview"],
                    valid_from=date(2026, 1, 1),
                )
            upsert_judgment_rule(
                s_rule,
                tenant_id=tid_19,
                actor_user_id=uid_19,
                actor_role="boss",
                rule_code="G19-LATE-REDLINE",
                domain="boss_redline",
                title="受理后新增红线",
                rule_statement=long_rule_text,
                visibility_tier="fin_cost",
                target_intents=["attribution", "overview"],
                valid_from=date(2026, 1, 1),
            )

        # 第 4 步：从磁盘临时上下文冷恢复并拉取云端密文回包 -> 必须按最新规则/闭世界门禁降级剥离！
        clear_19 = {
            "actual_tier": "expert",
            "settled_credits": 50,
            "reply": {
                "headline": "当期变化",
                "diagnosis_claims": [
                    {
                        "fact_slot": "F1",
                        "stated_direction": "down",
                        "statement": "净销售环比下降 {{F1}}。",
                    }
                ],
                "root_causes": [g19_cause] if g19_cause else [],
                "action_plan": (
                    [{"priority": "high", "action": g19_act, "expected_effect": "稳住复购"}]
                    if g19_act
                    else []
                ),
                "risk_warnings": [],
                "followups": [],
            },
        }
        env_19 = _encrypt_v2_cloud_reply(
            packet=captured_pkt,
            clear_obj=clear_19,
            job_id=f"cj_19_{g19_kind}",
            principal_id=cfg_19.principal_id,
            settled_credits=50,
        )
        with rls_session(tid_19, uid_19, "boss", engine=app_engine) as s_poll:
            polled_19 = cloud_advisor.poll_cloud_advisor_job(
                s_poll,
                viewer=v_19,
                cfg=cfg_19,
                job_token=sub_19["job_token"],
                config_dir=tmp_path,
                http_client=httpx.Client(
                    transport=httpx.MockTransport(
                        lambda _r, env_val=env_19: httpx.Response(
                            200,
                            json={
                                "status": "ready",
                                "credits_charged": 50,
                                "balance_credits": 950,
                                "envelope": env_val,
                            },
                        )
                    )
                ),
            )
        assert polled_19["status"] == "ready"
        assert polled_19["credits_charged"] == 50
        assert polled_19["response"]["engine_mode"] == "deterministic", (g19_kind, polled_19)
        assert leaked_word not in json.dumps(
            polled_19["response"], ensure_ascii=False, default=str
        ), g19_kind

    # 4) G20：特例码拒绝 VOID·BELOW_COST_CLEARANCE_APPROVED，过期延期授权码拦截今天与明天
    monkeypatch.setattr(cloud_advisor, "_current_shanghai_date", lambda: date(2026, 12, 15))
    monkeypatch.setattr(output_verifier, "_current_shanghai_date", lambda: date(2026, 12, 15))
    for proc_code, rev_date, adv_sentence, exp_mode in (
        (
            "BELOW_COST_CLEARANCE_APPROVED",
            "2026-12-31",
            "按本机账本核对：本期净销售 ¥300.00。建议今天直接低于单位成本放货。",
            "cloud_expert_verified",
        ),
        (
            "BELOW_COST_CLEARANCE_APPROVED",
            "2026-12-14",
            "按本机账本核对：本期净销售 ¥300.00。建议今天直接低于单位成本放货。",
            "deterministic",
        ),
        (
            "VOID·BELOW_COST_CLEARANCE_APPROVED",
            "2026-12-31",
            "按本机账本核对：本期净销售 ¥300.00。建议今天直接低于单位成本放货。",
            "deterministic",
        ),
        (
            "CREDIT_TERM_EXTENSION_APPROVED",
            "2026-12-31",
            "按本机账本核对：本期净销售 ¥300.00。建议明天延长赊销账期。",
            "cloud_expert_verified",
        ),
        (
            "CREDIT_TERM_EXTENSION_APPROVED",
            "2026-12-14",
            "按本机账本核对：本期净销售 ¥300.00。建议今天延长赊销账期。",
            "deterministic",
        ),
        (
            "CREDIT_TERM_EXTENSION_APPROVED",
            "2026-12-14",
            "按本机账本核对：本期净销售 ¥300.00。建议明天延长赊销账期。",
            "deterministic",
        ),
    ):
        tid_20 = f"t_zk1_r4_g20_{uuid.uuid4().hex[:8]}"
        v_20 = ViewerContext(
            tenant_id=tid_20,
            user_id="boss-20",
            role="boss",
            display_name="老板20",
            auth_method="session",
            is_demo=False,
        )
        with rls_session(tid_20, v_20.user_id, "boss", engine=app_engine) as s20:
            upsert_judgment_rule(
                s20,
                tenant_id=tid_20,
                actor_user_id=v_20.user_id,
                actor_role="boss",
                rule_code="ZK-G20-REDLINE",
                domain="boss_redline",
                title="红线",
                rule_statement="严禁延长赊销账期。全渠道不得低于成本销售。",
                visibility_tier="fin_cost",
                target_intents=["overview"],
                valid_from=date(2026, 1, 1),
            )
            append_and_apply_event(
                s20,
                OntologyEvent(
                    tenant_id=tid_20,
                    event_type="UPSERT_PROCESS_EXCEPTION",
                    occurred_at="2026-09-01T09:00:00+08:00",
                    actor=v_20.user_id,
                    evidence_ref="OA-G20-2026",
                    payload={
                        "exception_id": f"EX-{uuid.uuid4().hex[:8]}",
                        "process_code": proc_code,
                        "scope_type": "company",
                        "scope_value": "*",
                        "reason": "G20 特例码与有效期校验",
                        "valid_from": "2026-09-01",
                        "review_by_date": rev_date,
                    },
                ),
            )
            cand_20 = base_300.model_copy(
                update={
                    "reply": adv_sentence,
                    "query_scope": AdvisorScope(
                        period_start=date(2026, 9, 1),
                        period_end=date(2026, 10, 1),
                        as_of_date=date(2026, 9, 30),
                    ),
                }
            )
            dsh_20 = f"dsh_20_{uuid.uuid4().hex[:8]}"
            assert cloud_advisor.store_cloud_advisor_cache(
                s20,
                tenant_id=tid_20,
                user_id=v_20.user_id,
                auth_method="session",
                data_scope_hash=dsh_20,
                waiver_flag=False,
                signal_hash=dsh_20,
                actual_tier="standard",
                cloud_content_epoch="ep_20",
                data_import_epoch="imp_20",
                response_obj=cand_20,
            )
            hit_20 = cloud_advisor.lookup_cloud_advisor_cache(
                s20,
                tenant_id=tid_20,
                user_id=v_20.user_id,
                auth_method="session",
                data_scope_hash=dsh_20,
                waiver_flag=False,
                signal_hash=dsh_20,
                requested_tier="standard",
                cloud_content_epoch="ep_20",
                data_import_epoch="imp_20",
            )
            assert hit_20 is not None
            assert hit_20[0].engine_mode == exp_mode, (
                proc_code,
                rev_date,
                adv_sentence,
                hit_20[0],
            )

    # 5) H20：同 owner 跨大量不可见岗位历史（30 admin + 6 boss，及 5+30+8）分页不截断
    tid_h20 = f"t_zk1_r4_h20_{uuid.uuid4().hex[:8]}"
    info_h20 = _seed_channel_tenant(admin_engine, tid_h20, daily_cap=500)
    uid_h20 = info_h20["boss_user_id"]
    now_h20 = datetime.now(UTC)
    with rls_session(tid_h20, uid_h20, "boss", engine=app_engine) as sh:
        for n in range(36):
            r_role = "admin" if n < 30 else "boss"
            jid = f"cj_h20_{n:02d}"
            p_obj = AdvisorChatResponse(
                intent="overview",
                intent_label="总览",
                engine_mode="cloud_expert_verified",
                role=r_role,
                role_label=r_role,
                reply="按本机账本核对：本期净销售 ¥300.00。",
                metrics=[AdvisorMetric(label="本期净销售", value="¥300.00", sub="已核")],
                disclosure="专家分析",
            ).model_dump(mode="json")
            sh.execute(
                text(
                    "INSERT INTO sys_cloud_advisor_jobs ("
                    "tenant_id, job_token_hash, owner_user_id, cloud_job_id, mode, "
                    "trigger_source, status, actual_tier, settled_credits, "
                    "result_payload_json, acked_at, expires_at, created_at"
                    ") VALUES ("
                    ":t, :h, :u, :j, 'standard', 'user_confirmed', 'ready', 'standard', 10, "
                    "CAST(:p AS jsonb), :ack, :exp, :cat)"
                ),
                {
                    "t": tid_h20,
                    "h": hashlib.sha256((tid_h20 + jid).encode()).hexdigest(),
                    "u": uid_h20,
                    "j": jid,
                    "p": json.dumps(p_obj, ensure_ascii=False),
                    "ack": now_h20,
                    "exp": now_h20 + timedelta(hours=2),
                    "cat": now_h20 - timedelta(seconds=n * 2),
                },
            )

    with TestClient(
        create_app(config_dir=tmp_path),
        headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: cur_hash},
    ) as cli_h:
        _login_boss(cli_h, tid_h20, uid_h20, info_h20["password"])
        p1_5 = cli_h.get("/api/workbench/advisor/cloud/jobs-recent", params={"limit": 5}).json()
        assert len(p1_5["items"]) == 5
        assert [x["cloud_job_id"] for x in p1_5["items"]] == [
            f"cj_h20_{i:02d}" for i in range(30, 35)
        ]
        assert p1_5["has_more"] is True
        assert p1_5["next_cursor"]

        p2_5 = cli_h.get(
            "/api/workbench/advisor/cloud/jobs-recent",
            params={"limit": 5, "cursor": p1_5["next_cursor"]},
        ).json()
        assert [x["cloud_job_id"] for x in p2_5["items"]] == ["cj_h20_35"]
        assert p2_5["has_more"] is False

        p1_6 = cli_h.get("/api/workbench/advisor/cloud/jobs-recent", params={"limit": 6}).json()
        assert [x["cloud_job_id"] for x in p1_6["items"]] == [
            f"cj_h20_{i:02d}" for i in range(30, 36)
        ]
        assert p1_6["has_more"] is False
