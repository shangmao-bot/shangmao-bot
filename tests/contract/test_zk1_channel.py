"""ZK1-02 / ZK1-03 契约测试：统一通道限制、禁扣分零旁路与计费顺序（T08、T13、T20）。"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash
from shangmao.auth.service import create_readonly_api_token, create_user_account
from shangmao.v2_config.compiler import ConfigCandidate, compile_config, write_lock_file
from tests.zk1_fixtures import seed_s1_two_stores_two_months

pytestmark = pytest.mark.contract


def _seed_channel_tenant(
    admin_engine,
    tenant_id: str,
    *,
    cloud_enabled: bool = True,
    byok_enabled: bool = True,
    daily_cap: int = 500,
    admin_auto_expert: bool = False,
) -> dict[str, Any]:
    boss_uname = f"zk1_boss_{uuid.uuid4().hex[:8]}"
    sales_uname = f"zk1_sales_{uuid.uuid4().hex[:8]}"
    fin_uname = f"zk1_fin_{uuid.uuid4().hex[:8]}"
    pwd = "Zk1ChannelPass2026!"

    with Session(admin_engine) as db, db.begin():
        s1_info = seed_s1_two_stores_two_months(db, tenant_id)
        u_boss = create_user_account(
            db,
            tenant_id=tenant_id,
            username=boss_uname,
            display_name="ZK1老板",
            role="boss",
            password=pwd,
        )
        u_sales = create_user_account(
            db,
            tenant_id=tenant_id,
            username=sales_uname,
            display_name="ZK1销售A",
            role="sales",
            password=pwd,
        )
        u_fin = create_user_account(
            db,
            tenant_id=tenant_id,
            username=fin_uname,
            display_name="ZK1财务",
            role="finance",
            password=pwd,
        )
        db.execute(
            text(
                "INSERT INTO sys_cloud_advisor_config ("
                "  tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id,"
                "  ed25519_pubkey_fingerprint, privacy_tier, cloud_sensitive_signal_waiver,"
                "  allowed_roles_json, per_user_daily_credit_cap, consent_accepted_at,"
                "  consent_accepted_by, activated_at, byok_enabled, byok_provider,"
                "  byok_base_url, byok_model, admin_auto_expert_enabled,"
                "  admin_auto_expert_daily_cap,"
                "  last_cloud_config_version, last_cloud_content_epoch, last_cloud_tariff_json"
                ") VALUES ("
                "  :tid, :ce, 'https://advisor.xinjingxiao.com', 'inst_zk1_01', 'princ_zk1_01',"
                "  'fp_zk1', 'strict_ratio', true,"
                "  CAST('[\"boss\", \"admin\"]' AS jsonb), :cap, now(),"
                "  :buid, now(), :be, 'deepseek',"
                "  'https://api.deepseek.com', 'deepseek-chat', :aae, 150,"
                "  1, 'ep_zk1_v1', CAST(:tjson AS jsonb)"
                ")"
            ),
            {
                "tid": tenant_id,
                "ce": cloud_enabled,
                "cap": daily_cap,
                "buid": u_boss.username,
                "be": byok_enabled,
                "aae": admin_auto_expert,
                "tjson": (
                    '{"standard":10,"expert":50,"economy":0,'
                    '"per_user_daily_auto_standard_cap":100}'
                ),
            },
        )
        boss_pk = u_boss.user_pk
        boss_uid = u_boss.username
        sales_uid = u_sales.username
        fin_uid = u_fin.username

    _, raw_bearer = create_readonly_api_token(
        tenant_id=tenant_id,
        user_pk=boss_pk,
        label="zk1_ro_token",
        engine=admin_engine,
    )
    return {
        "tenant_id": tenant_id,
        "password": pwd,
        "boss_username": boss_uname,
        "boss_user_id": boss_uid,
        "sales_username": sales_uname,
        "sales_user_id": sales_uid,
        "finance_username": fin_uname,
        "finance_user_id": fin_uid,
        "readonly_bearer": raw_bearer,
        **s1_info,
    }


def _install_gateway_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {
        "legacy_polish": 0,
        "cloud_submit": 0,
        "byok": 0,
        "reserve_auto_std": 0,
        "reserve_admin_exp": 0,
        "issue_confirm": 0,
    }

    class _SpyPolishGateway:
        def chat(self, messages, **_kwargs) -> str:
            counts["legacy_polish"] += 1
            for msg in messages:
                if msg.get("role") == "user":
                    marker = "已核摘要："
                    content = str(msg.get("content") or "")
                    idx = content.find(marker)
                    if idx >= 0:
                        return content[idx + len(marker) :].strip()
            return ""

    monkeypatch.setattr(
        ai_advisor.LLMGateway,
        "from_settings",
        classmethod(lambda cls, **_kw: _SpyPolishGateway()),
    )

    orig_reserve_std = cloud_advisor.try_reserve_local_auto_standard_cap
    orig_reserve_exp = cloud_advisor.try_reserve_local_admin_auto_expert_cap
    orig_issue_tok = cloud_advisor.issue_confirm_token

    def _spy_reserve_std(*args, **kwargs):
        counts["reserve_auto_std"] += 1
        return orig_reserve_std(*args, **kwargs)

    def _spy_reserve_exp(*args, **kwargs):
        counts["reserve_admin_exp"] += 1
        return orig_reserve_exp(*args, **kwargs)

    def _spy_issue_tok(*args, **kwargs):
        counts["issue_confirm"] += 1
        return orig_issue_tok(*args, **kwargs)

    def _spy_submit(*_args, **_kwargs):
        counts["cloud_submit"] += 1
        return {"job_token": f"job_zk1_{counts['cloud_submit']}_0123456789", "poll_after_ms": 800}

    def _spy_byok(*, local_draft, **_kwargs):
        counts["byok"] += 1
        return local_draft.model_copy(update={"engine_mode": "byok_verified"})

    monkeypatch.setattr(cloud_advisor, "try_reserve_local_auto_standard_cap", _spy_reserve_std)
    monkeypatch.setattr(cloud_advisor, "try_reserve_local_admin_auto_expert_cap", _spy_reserve_exp)
    monkeypatch.setattr(cloud_advisor, "issue_confirm_token", _spy_issue_tok)
    monkeypatch.setattr(cloud_advisor, "submit_cloud_advisor_job", _spy_submit)
    monkeypatch.setattr(cloud_advisor, "run_byok_advisor_reply", _spy_byok)
    return counts


def _reset_counts(counts: dict[str, int]) -> None:
    for k in list(counts):
        counts[k] = 0
    ai_advisor.reset_advisor_rate_limits()


def test_zk1_02_t08_t20_channel_intersection_and_local_polish_bypass_closed(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-02-link-secret-00000000000000")

    tid = f"t_zk1_02_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=True, byok_enabled=True)
    counts = _install_gateway_spies(monkeypatch)

    app = create_app(config_dir=tmp_path)
    hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    qparams = {
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }

    with TestClient(app) as boss_c:
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": info["boss_username"], "password": info["password"]},
            ).status_code
            == 200
        )

        # 1) 本机直查 + 旧客户端传 allow_llm_polish=True -> 旧润色/云端/自有模型/预留/提交全为 0
        _reset_counts(counts)
        r_local = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "销售有什么建议？",
                "advisor_channel": "local",
                "allow_llm_polish": True,
            },
        )
        assert r_local.status_code == 200, r_local.text
        d_local = r_local.json()
        assert d_local["engine_mode"] == "deterministic"
        assert d_local["cloud_cta"] is None
        assert all(v == 0 for v in counts.values()), counts

        # 2) “只用本地，销售有什么建议”（即使通道选 auto 或 byok） -> 全部外部与计费计数为 0
        for ch in ("auto", "byok", "cloud_standard"):
            _reset_counts(counts)
            r_only_local = boss_c.post(
                "/api/workbench/advisor/chat",
                params=qparams,
                headers=hdrs,
                json={
                    "message": "只用本地，销售有什么建议",
                    "advisor_channel": ch,
                    "allow_llm_polish": True,
                },
            )
            assert r_only_local.status_code == 200
            assert r_only_local.json()["engine_mode"] == "deterministic"
            assert r_only_local.json()["cloud_cta"] is None
            assert all(v == 0 for v in counts.values()), (ch, counts)

        # 3) “不要上云/不用云端” -> 无远端调用、无确认条、无预留
        for q_nocloud in ("不要上云，销售有什么建议", "不用云端，为什么销售额下降了"):
            for ch in ("auto", "cloud_standard", "cloud_expert", "byok"):
                _reset_counts(counts)
                r_nc = boss_c.post(
                    "/api/workbench/advisor/chat",
                    params=qparams,
                    headers=hdrs,
                    json={
                        "message": q_nocloud,
                        "advisor_channel": ch,
                        "allow_llm_polish": True,
                    },
                )
                assert r_nc.status_code == 200
                assert r_nc.json()["engine_mode"] == "deterministic"
                assert r_nc.json()["cloud_cta"] is None
                assert all(v == 0 for v in counts.values()), (q_nocloud, ch, counts)

        # 4) “别扣积分”“不要扣积分”“别花钱” + 业务问题 -> 0 预留、0 提交、0 引导误购，价格不明留本机
        for q_nopaid in (
            "别扣积分，销售有什么建议",
            "不要扣积分，销售有什么建议",
            "别花钱，为什么销售额下降了",
        ):
            for ch in ("auto", "cloud_standard", "byok"):
                _reset_counts(counts)
                r_np = boss_c.post(
                    "/api/workbench/advisor/chat",
                    params=qparams,
                    headers=hdrs,
                    json={
                        "message": q_nopaid,
                        "advisor_channel": ch,
                        "allow_llm_polish": True,
                    },
                )
                assert r_np.status_code == 200
                body_np = r_np.json()
                assert body_np["engine_mode"] == "deterministic"
                assert body_np["cloud_cta"] is None
                assert all(v == 0 for v in counts.values()), (q_nopaid, ch, counts)

        # 4b) 受限请求的紧邻短追问（“为什么？”）不得解除禁扣费限制
        _reset_counts(counts)
        r_restricted_t1 = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "不要扣积分，松林超市净销售额是多少",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
        )
        assert r_restricted_t1.status_code == 200
        t1_data = r_restricted_t1.json()
        _reset_counts(counts)
        r_restricted_t2 = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "为什么？",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
                "prev_intent": t1_data["intent"],
                "prev_scope": t1_data["query_scope"],
                "prev_turn_ts": int(time.time()),
            },
        )
        assert r_restricted_t2.status_code == 200
        assert r_restricted_t2.json()["cloud_cta"] is None
        assert all(v == 0 for v in counts.values()), counts

        # 5) “不要只报数字，请分析原因” -> 不误判成禁用分析，按已有授权签发专家确认条
        _reset_counts(counts)
        r_want_analysis = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "不要只报数字，请分析销售额下滑的原因",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
        )
        assert r_want_analysis.status_code == 200
        d_wa = r_want_analysis.json()
        assert d_wa["route_decision"] == "confirm_expert"
        assert d_wa["cloud_cta"] is not None
        assert d_wa["cloud_cta"]["kind"] == "confirm_cloud_diagnosis"
        assert counts["cloud_submit"] == 0
        assert counts["reserve_auto_std"] == 0

        # 6) 无限制已获授权对照：自动模式标准建议题 -> 1 次预留 + 1 次云端提交
        _reset_counts(counts)
        r_allowed_cloud = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "销售提升有什么建议？",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
        )
        assert r_allowed_cloud.status_code == 200
        d_ac = r_allowed_cloud.json()
        assert d_ac["engine_mode"] == "cloud_expert_pending"
        assert counts["reserve_auto_std"] == 1
        assert counts["cloud_submit"] == 1

        # 7) 受限岗位视角（role_lens="ops"）不能借显式选 cloud_expert 或 byok 放宽限制
        for ch in ("cloud_expert", "byok"):
            _reset_counts(counts)
            r_lens = boss_c.post(
                "/api/workbench/advisor/chat",
                params=qparams,
                headers=hdrs,
                json={
                    "message": "销售提升有什么建议？",
                    "advisor_channel": ch,
                    "role_lens": "ops",
                    "allow_llm_polish": True,
                },
            )
            assert r_lens.status_code == 200
            assert r_lens.json()["engine_mode"] == "deterministic"
            assert all(v == 0 for v in counts.values()), (ch, counts)

    # 8) 只读 Bearer Token 与销售角色不能借显式选通道放宽
    with TestClient(app) as ro_c:
        _reset_counts(counts)
        r_ro = ro_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers={**hdrs, "Authorization": f"Bearer {info['readonly_bearer']}"},
            json={
                "message": "销售提升有什么建议？",
                "advisor_channel": "cloud_standard",
                "allow_llm_polish": True,
            },
        )
        assert r_ro.status_code == 200
        assert r_ro.json()["engine_mode"] == "deterministic"
        assert all(v == 0 for v in counts.values()), counts

    with TestClient(app) as sales_c:
        assert (
            sales_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": info["sales_username"], "password": info["password"]},
            ).status_code
            == 200
        )
        _reset_counts(counts)
        r_sales = sales_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "销售提升有什么建议？",
                "advisor_channel": "cloud_standard",
                "allow_llm_polish": True,
            },
        )
        assert r_sales.status_code == 200
        assert r_sales.json()["engine_mode"] == "deterministic"
        assert all(v == 0 for v in counts.values()), counts

    # 9) 未启用云端与 BYOK 时：自动模式下符合条件的旧润色仍可正常工作，而 local 严禁调用
    tid_polish = f"t_zk1_02_pol_{uuid.uuid4().hex[:8]}"
    info_pol = _seed_channel_tenant(
        admin_engine, tid_polish, cloud_enabled=False, byok_enabled=False
    )
    with TestClient(app) as pol_c:
        assert (
            pol_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": info_pol["boss_username"], "password": info_pol["password"]},
            ).status_code
            == 200
        )
        _reset_counts(counts)
        r_auto_pol = pol_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "本期生意怎么样？",
                "intent": "overview",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
        )
        assert r_auto_pol.status_code == 200
        assert r_auto_pol.json()["engine_mode"] == "llm_verified", (counts, r_auto_pol.json())
        assert counts["legacy_polish"] == 1

        # 写入租户 V2 纯本地锁后，显式选通道或 auto 均必须 0 外部调用
        tdir = tmp_path / tid_polish
        tdir.mkdir(parents=True, exist_ok=True)
        compiled = compile_config(
            tid_polish,
            [
                ConfigCandidate(
                    "security.deployment_mode",
                    "pure_on_premise_template_only",
                    "L1_security_and_safety_floor",
                    "q_sec_lock",
                    signoff_owner="老板",
                    evidence_ref="EV-ZK1-02",
                )
            ],
            available_evidence_refs={"EV-ZK1-02"},
            allowed_signoff_owners={"老板"},
        )
        write_lock_file(compiled, tdir)
        _reset_counts(counts)
        r_locked = pol_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "本期生意怎么样？",
                "intent": "overview",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
        )
        assert r_locked.status_code == 200
        assert r_locked.json()["engine_mode"] == "deterministic"
        assert all(v == 0 for v in counts.values()), counts


def test_zk1_03_t08_t13_confirm_bindings_budget_cap_and_store_cache_isolation(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-03-link-secret-00000000000000")

    tid = f"t_zk1_03_{uuid.uuid4().hex[:8]}"
    # 总日上限 45 分；tariff JSON 中 standard=20, expert=50, daily_auto_standard_cap=20
    info = _seed_channel_tenant(
        admin_engine, tid, cloud_enabled=True, byok_enabled=False, daily_cap=45
    )
    with Session(admin_engine) as db, db.begin():
        db.execute(
            text(
                "UPDATE sys_cloud_advisor_config "
                "SET allowed_roles_json = CAST('[\"boss\", \"admin\", \"finance\"]' AS jsonb), "
                "    last_cloud_tariff_json = CAST(:tj AS jsonb) "
                "WHERE tenant_id = :tid"
            ),
            {
                "tid": tid,
                "tj": (
                    '{"standard":20,"expert":50,"economy":0,'
                    '"per_user_daily_auto_standard_cap":20}'
                ),
            },
        )

    events: list[str] = []
    orig_issue = cloud_advisor.issue_confirm_token
    orig_verify = cloud_advisor.verify_and_consume_confirm_token
    orig_cache = cloud_advisor.lookup_cloud_advisor_cache
    orig_res_std = cloud_advisor.try_reserve_local_auto_standard_cap

    def _rec_issue(*args, **kwargs):
        events.append(f"issue:{kwargs.get('chosen_tier')}")
        return orig_issue(*args, **kwargs)

    def _rec_verify(*args, **kwargs):
        ok, reason = orig_verify(*args, **kwargs)
        events.append(f"verify:{kwargs.get('chosen_tier')}:{reason}")
        return ok, reason

    def _rec_cache(*args, **kwargs):
        hit = orig_cache(*args, **kwargs)
        hit_tag = "hit" if hit is not None else "miss"
        events.append(
            f"cache:{kwargs.get('requested_tier')}:{hit_tag}:{kwargs.get('data_scope_hash')}"
        )
        return hit

    def _rec_res_std(*args, **kwargs):
        ok, after = orig_res_std(*args, **kwargs)
        events.append(f"reserve_std:{kwargs.get('credits_delta')}:{ok}")
        return ok, after

    def _rec_submit(*args, **kwargs):
        events.append(f"submit:{kwargs.get('mode')}:{kwargs.get('trigger_source')}")
        jtok = f"job_zk103_{len(events)}_{uuid.uuid4().hex[:12]}"
        return {"job_token": jtok, "poll_after_ms": 800}

    monkeypatch.setattr(cloud_advisor, "issue_confirm_token", _rec_issue)
    monkeypatch.setattr(cloud_advisor, "verify_and_consume_confirm_token", _rec_verify)
    monkeypatch.setattr(cloud_advisor, "lookup_cloud_advisor_cache", _rec_cache)
    monkeypatch.setattr(cloud_advisor, "try_reserve_local_auto_standard_cap", _rec_res_std)
    monkeypatch.setattr(cloud_advisor, "submit_cloud_advisor_job", _rec_submit)

    app = create_app(config_dir=tmp_path)
    hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    qparams = {
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }

    with TestClient(app) as boss_c, TestClient(app) as fin_c:
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": info["boss_username"], "password": info["password"]},
            ).status_code
            == 200
        )
        assert (
            fin_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": info["finance_username"], "password": info["password"]},
            ).status_code
            == 200
        )

        # 1) 禁止调用时不签发确认、不查缓存、不预留、不提交
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_ban = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "不要扣积分，为什么销售额下降了", "advisor_channel": "auto"},
        )
        assert r_ban.status_code == 200
        assert r_ban.json()["cloud_cta"] is None
        assert events == []

        # 2) 首笔 auto_standard（预留 20 分，总上限 45 分剩 25 分）：cache -> reserve -> submit
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_auto1 = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_auto1.status_code == 200
        assert [e.split(":")[0] for e in events] == ["cache", "reserve_std", "submit"], events

        # 3) 第二笔 auto_standard：自动上限 20 已满，剩余 25 < expert(50)，禁签 expert 令牌
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_auto2 = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "门店动销提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_auto2.status_code == 200
        cta2 = r_auto2.json()["cloud_cta"]
        assert cta2 is not None
        assert cta2["standard_confirm_token"] != ""
        assert cta2["expert_confirm_token"] == "", (
            "剩余日预算仅 25 分，严禁签发 50 分的 expert_confirm_token",
            cta2,
        )

        # 4) 确认令牌强绑定：跨用户、换档位、改问题、旧版本、调视角与重放均 0 新增购买
        std_tok = cta2["standard_confirm_token"]
        msg_id = cta2["confirm_message_id"]
        orig_q = cta2["original_message"]

        # 4a) 另一已授权用户（finance）盗用确认令牌 -> 0 提交
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_other_user = fin_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": orig_q,
                "advisor_channel": "cloud_standard",
                "trigger_source": "user_confirmed",
                "confirm_token": std_tok,
                "confirm_message_id": msg_id,
                "chosen_tier": "standard",
                "expected_config_version": 1,
            },
        )
        assert r_other_user.status_code == 200
        assert not any(e.startswith("submit:") for e in events), events

        # 4b) 篡改档位（拿 standard 令牌请求 expert） -> 0 提交
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_wrong_tier = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": orig_q,
                "advisor_channel": "cloud_expert",
                "trigger_source": "user_confirmed",
                "confirm_token": std_tok,
                "confirm_message_id": msg_id,
                "chosen_tier": "expert",
                "expected_config_version": 1,
            },
        )
        assert r_wrong_tier.status_code == 200
        assert not any(e.startswith("submit:") for e in events), events

        # 4c) 篡改问题文本 -> signal_hash 不匹配 -> 0 提交且不消耗合法 nonce
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_wrong_q = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "完全不同的另一个销售建议问题？",
                "advisor_channel": "cloud_standard",
                "trigger_source": "user_confirmed",
                "confirm_token": std_tok,
                "confirm_message_id": msg_id,
                "chosen_tier": "standard",
                "expected_config_version": 1,
            },
        )
        assert r_wrong_q.status_code == 200
        assert not any(e.startswith("submit:") for e in events), events

        # 4d) 切换受限视角后再确认 -> 0 提交
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_lens_conf = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": orig_q,
                "advisor_channel": "cloud_standard",
                "role_lens": "ops",
                "trigger_source": "user_confirmed",
                "confirm_token": std_tok,
                "confirm_message_id": msg_id,
                "chosen_tier": "standard",
                "expected_config_version": 1,
            },
        )
        assert r_lens_conf.status_code == 200
        assert events == []

        # 4e) 过期配置版本 -> tariff_changed 拦截，0 提交
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_bad_ver = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": orig_q,
                "advisor_channel": "cloud_standard",
                "trigger_source": "user_confirmed",
                "confirm_token": std_tok,
                "confirm_message_id": msg_id,
                "chosen_tier": "standard",
                "expected_config_version": 99,
            },
        )
        assert r_bad_ver.status_code == 200
        assert not any(e.startswith("submit:") for e in events), events

        # 4f) 原身份、原范围、原问题正常确认 -> 严格 verify -> cache -> submit 1 次
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_ok_conf = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": orig_q,
                "advisor_channel": "cloud_standard",
                "trigger_source": "user_confirmed",
                "confirm_token": std_tok,
                "confirm_message_id": msg_id,
                "chosen_tier": "standard",
                "expected_config_version": 1,
            },
        )
        assert r_ok_conf.status_code == 200
        assert r_ok_conf.json()["engine_mode"] == "cloud_expert_pending"
        assert [e.split(":")[0] for e in events] == ["verify", "cache", "submit"], events

        # 4g) 重复确认同一令牌 -> nonce_replayed 拦截，0 提交
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        r_replay = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": orig_q,
                "advisor_channel": "cloud_standard",
                "trigger_source": "user_confirmed",
                "confirm_token": std_tok,
                "confirm_message_id": msg_id,
                "chosen_tier": "standard",
                "expected_config_version": 1,
            },
        )
        assert r_replay.status_code == 200
        assert not any(e.startswith("submit:") for e in events), events

        # 5) 不同门店查询的 data_scope_hash 必须隔离（防止不同门店缓存碰撞）
        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        fin_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "松林超市销售提升有什么建议？", "advisor_channel": "auto"},
        )
        dsh_songlin = next(e.split(":")[-1] for e in events if e.startswith("cache:"))

        events.clear()
        ai_advisor.reset_advisor_rate_limits()
        fin_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "水岸超市销售提升有什么建议？", "advisor_channel": "auto"},
        )
        dsh_shuian = next(e.split(":")[-1] for e in events if e.startswith("cache:"))
        assert dsh_songlin != dsh_shuian, "不同门店的 data_scope_hash 严禁相同"


def test_zk1_03_t13_insufficient_rejected_timeout_unknown_and_settled_fallback(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from shangmao.db.session import rls_session

    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-03b-link-secret-0000000000000")

    tid = f"t_zk1_03b_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(
        admin_engine,
        tid,
        cloud_enabled=True,
        byok_enabled=False,
        daily_cap=500,
        admin_auto_expert=True,
    )

    app = create_app(config_dir=tmp_path)
    hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    qparams = {
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }

    submit_mode = {"behavior": "402", "calls": 0}
    orig_submit = cloud_advisor.submit_cloud_advisor_job

    def _controlled_submit(session, **kwargs):
        submit_mode["calls"] += 1
        beh = submit_mode["behavior"]
        if beh == "402":
            tx = httpx.MockTransport(
                lambda _r: httpx.Response(
                    402,
                    json={"code": "credits_exhausted", "extra": {"balance_credits": 0}},
                )
            )
        elif beh == "connect_refused":
            def _raise_conn(req: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("connection refused", request=req)
            tx = httpx.MockTransport(_raise_conn)
        elif beh == "read_timeout_unknown":
            def _raise_timeout(req: httpx.Request) -> httpx.Response:
                raise httpx.ReadTimeout("timed out after request sent", request=req)
            tx = httpx.MockTransport(_raise_timeout)
        else:
            tx = httpx.MockTransport(
                lambda _r: httpx.Response(
                    202, json={"job_id": f"cj_zk103_{submit_mode['calls']}", "status": "running"}
                )
            )
        return orig_submit(session, http_client=httpx.Client(transport=tx), **kwargs)

    # 为真实签名提交预先激活本机 Ed25519 密钥
    with Session(admin_engine) as db, db.begin():
        act_tx = httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "instance_id": "inst_zk1_01",
                    "principal_id": "princ_zk1_01",
                    "wallet": {
                        "balance_credits": 500,
                        "config_version": 1,
                        "cloud_content_epoch": "ep_zk1_v1",
                        "tariff": {
                            "standard": 10,
                            "expert": 50,
                            "economy": 0,
                            "per_user_daily_auto_standard_cap": 100,
                        },
                    },
                },
            )
        )
        cloud_advisor.activate_cloud_advisor(
            db,
            tenant_id=tid,
            actor_user_id=info["boss_user_id"],
            activation_code="ZK1-ACTIVATE-CODE-2026-ABCD",
            cloud_base_url="https://advisor.xinjingxiao.com",
            consent_accepted=True,
            config_dir=tmp_path,
            http_client=httpx.Client(transport=act_tx),
        )
        db.execute(
            text(
                "UPDATE sys_cloud_advisor_config "
                "SET admin_auto_expert_enabled = true, admin_auto_expert_daily_cap = 150, "
                "    cloud_sensitive_signal_waiver = true "
                "WHERE tenant_id = :tid"
            ),
            {"tid": tid},
        )

    monkeypatch.setattr(cloud_advisor, "submit_cloud_advisor_job", _controlled_submit)

    def _usage() -> dict[str, int]:
        with rls_session(tid, info["boss_user_id"], "boss", engine=app_engine) as s:
            return cloud_advisor.get_user_daily_usage_detail(s, tid, info["boss_user_id"])

    with TestClient(app) as boss_c:
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": info["boss_username"], "password": info["password"]},
            ).status_code
            == 200
        )

        # A) 额度不足（HTTP 402）：释放本地预留额度，实扣 0，不伪称已退款
        submit_mode["behavior"] = "402"
        submit_mode["calls"] = 0
        ai_advisor.reset_advisor_rate_limits()
        r_402 = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_402.status_code == 200
        assert submit_mode["calls"] == 1
        assert _usage() == {
            "credits_used": 0,
            "auto_standard_credits_used": 0,
            "admin_auto_expert_credits_used": 0,
        }
        assert "已退款" not in r_402.json()["disclosure"]

        # B) 明确未受理（ConnectError）：释放本地预留额度，实扣 0
        submit_mode["behavior"] = "connect_refused"
        submit_mode["calls"] = 0
        ai_advisor.reset_advisor_rate_limits()
        r_conn = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "为什么销售额下降了？", "advisor_channel": "auto"},
        )
        assert r_conn.status_code == 200
        assert submit_mode["calls"] == 1
        assert _usage() == {
            "credits_used": 0,
            "auto_standard_credits_used": 0,
            "admin_auto_expert_credits_used": 0,
        }
        assert "已退款" not in r_conn.json()["disclosure"]

        # C) 提交后超时且结果未知（ReadTimeout）：禁重提、禁提前释放预留或伪称已退款/未收费
        submit_mode["behavior"] = "read_timeout_unknown"
        submit_mode["calls"] = 0
        ai_advisor.reset_advisor_rate_limits()
        r_to = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_to.status_code == 200
        assert submit_mode["calls"] == 1
        u_after_to = _usage()
        assert u_after_to["auto_standard_credits_used"] == 10, u_after_to
        disc_to = r_to.json()["disclosure"]
        assert "待核" in disc_to, disc_to
        assert "已退款" not in disc_to
        assert "未产生费用" not in disc_to

        # D) 管理员自动专家：已结算 50 分但核验失败 -> 记实扣 50、退免确认预占、重取不重购
        submit_mode["behavior"] = "accepted"
        submit_mode["calls"] = 0
        ai_advisor.reset_advisor_rate_limits()
        r_acc = boss_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "为什么销售额下降了？", "advisor_channel": "auto"},
        )
        assert r_acc.status_code == 200
        jtok = r_acc.json()["cloud_job_token"]
        assert jtok
        assert _usage()["admin_auto_expert_credits_used"] == 50

        # 构造伪造裸数字违规加密回包（已结算 50 分但未过本地复检）
        import base64
        import hashlib
        import json as _json

        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        tok_hash = hashlib.sha256(jtok.encode("utf-8")).hexdigest()
        ctx_job = cloud_advisor._JOB_CACHE.get(tid, info["boss_user_id"], tok_hash)
        assert ctx_job is not None
        srv_priv = X25519PrivateKey.generate()
        srv_pub_b64 = base64.b64encode(srv_priv.public_key().public_bytes_raw()).decode("ascii")
        client_pub = ctx_job.x25519_priv.public_key()
        aes_key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=None, info=cloud_advisor.HKDF_INFO
        ).derive(srv_priv.exchange(client_pub))
        nonce = b"\x11" * 12
        aad_v1 = f"zhuoke-v1:{ctx_job.cloud_job_id}".encode("utf-8")
        bad_clear = {
            "reply": {
                "headline": "违规夹带裸数字 99999 元 {{F1}}",
                "diagnosis_claims": [{"statement": "{{F1}} 下降", "evidence_refs": ["F1"]}],
                "root_causes": ["违规编造"],
                "action_plan": [],
                "risk_warnings": [],
            }
        }
        ct = AESGCM(aes_key).encrypt(
            nonce, _json.dumps(bad_clear, ensure_ascii=False).encode("utf-8"), aad_v1
        )
        env_payload = {
            "status": "ready",
            "actual_tier": "expert",
            "credits_charged": 50,
            "balance_credits": 450,
            "envelope": {
                "aad_version": "v1",
                "ephemeral_server_pubkey_b64": srv_pub_b64,
                "nonce_b64": base64.b64encode(nonce).decode("ascii"),
                "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
            },
        }
        orig_poll = cloud_advisor.poll_cloud_advisor_job

        def _controlled_poll(session, **pkw):
            poll_tx = httpx.MockTransport(lambda _r: httpx.Response(200, json=env_payload))
            return orig_poll(session, http_client=httpx.Client(transport=poll_tx), **pkw)

        monkeypatch.setattr(cloud_advisor, "poll_cloud_advisor_job", _controlled_poll)

        r_poll1 = boss_c.get(f"/api/workbench/advisor/cloud/jobs/{jtok}", headers=hdrs)
        assert r_poll1.status_code == 200
        p1 = r_poll1.json()
        assert p1["status"] == "ready"
        assert p1["credits_charged"] == 50
        assert p1["response"]["engine_mode"] == "deterministic"
        assert "已退款" not in p1["response"]["disclosure"]
        u_settled = _usage()
        assert u_settled["credits_used"] == 50
        assert u_settled["admin_auto_expert_credits_used"] == 0

        # 清空缓存后再次取回同一任务：不得变成“再买一次”，也不得重复累加额度
        with rls_session(tid, info["boss_user_id"], "boss", engine=app_engine) as s:
            cloud_advisor.invalidate_cloud_advisor_cache(s, tenant_id=tid)
        submit_mode["calls"] = 0
        r_poll2 = boss_c.get(f"/api/workbench/advisor/cloud/jobs/{jtok}", headers=hdrs)
        assert r_poll2.status_code == 200
        assert r_poll2.json()["credits_charged"] == 50
        assert submit_mode["calls"] == 0
        assert _usage() == u_settled
