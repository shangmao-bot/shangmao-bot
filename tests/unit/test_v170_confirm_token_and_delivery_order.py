"""v1.7.0 8 要素确认凭证、严格 4 步交付顺序、AAD v2 防篡改与全路径防绕过单元测试。"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from shangmao.api import cloud_advisor, cockpit_assets, cockpit_routes
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric

pytestmark = pytest.mark.unit


class _FakeNonceResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount

    def __iter__(self) -> Any:
        return iter(())

    def all(self) -> list[Any]:
        return []


class _InMemoryNonceSession(Session):
    """仅用于单元测试的最小会话替身，模拟 sys_advisor_used_confirm_nonces 唯一主键约束。"""

    def __init__(self) -> None:
        super().__init__()
        self.used_nonces: set[str] = set()

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(stmt)
        p = params or {}
        if "DELETE FROM sys_advisor_used_confirm_nonces" in sql:
            return _FakeNonceResult(0)
        if "INSERT INTO sys_advisor_used_confirm_nonces" in sql:
            n = str(p["nonce"])
            if n in self.used_nonces:
                return _FakeNonceResult(0)
            self.used_nonces.add(n)
            return _FakeNonceResult(1)
        return _FakeNonceResult(0)


def _boss_viewer(user_id: str = "boss_1") -> ViewerContext:
    return ViewerContext(
        tenant_id="t_v170_unit",
        user_id=user_id,
        role="boss",
        display_name="测试老板",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )


def _draft() -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply="本期净销售 ¥39.62万，退货率 17.4%。",
        metrics=[
            AdvisorMetric(label="期间净销售额", value="39.62万", sub="同比下降 12.0%"),
            AdvisorMetric(label="退货率", value="17.4%", sub="环比上涨 +4.2%"),
        ],
        bullets=["重点排查退货异常门店。"],
        disclosure="本机账本直查",
    )


def test_v170_confirm_token_8_fields_ttl_bound_tamper_and_nonce_replay(tmp_path: Path) -> None:
    """8 要素 HMAC 凭证：验证签发、篡改拒、过期拒、超 600s 拒、跨人/换档/版本不符拒、重放拒。"""
    sess = _InMemoryNonceSession()
    now_ts = 1_800_000_000.0
    common: dict[str, Any] = {
        "tenant_id": "t_v170_unit",
        "user_id": "boss_1",
        "principal_id": "pr_12345",
        "message_id": "msg_abc",
        "signal_hash": "sig_hash_001",
        "config_version": 2,
        "chosen_tier": "expert",
        "config_dir": tmp_path,
    }
    tok = cloud_advisor.issue_confirm_token(**common, now_epoch=now_ts)

    # 1) 篡改载荷任一字节立即拒绝
    p_b64, s_b64 = tok.split(".", 1)
    tampered_payload = json.loads(
        base64.urlsafe_b64decode(p_b64 + "=" * (-len(p_b64) % 4)).decode("utf-8")
    )
    tampered_payload["chosen_tier"] = "standard"
    tp_b64 = (
        base64.urlsafe_b64encode(
            json.dumps(tampered_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    ok, reason = cloud_advisor.verify_and_consume_confirm_token(
        sess,  # type: ignore[arg-type]
        **common,
        token=f"{tp_b64}.{s_b64}",
        req_id="req_1",
        now_epoch=now_ts + 10,
    )
    assert not ok
    assert reason == "invalid_signature"

    # 2) 超长有效期（exp > now + 600s）直接拒绝
    ok, reason = cloud_advisor.verify_and_consume_confirm_token(
        sess,  # type: ignore[arg-type]
        **common,
        token=tok,
        req_id="req_1",
        now_epoch=now_ts - 5,
    )
    assert not ok
    assert reason == "token_expired_or_ttl_exceeded"

    # 3) 过期（now >= exp）直接拒绝
    ok, reason = cloud_advisor.verify_and_consume_confirm_token(
        sess,  # type: ignore[arg-type]
        **common,
        token=tok,
        req_id="req_1",
        now_epoch=now_ts + 600,
    )
    assert not ok
    assert reason == "token_expired_or_ttl_exceeded"

    # 4) 换人 / 换档 / 版本变更 / 信号变更全部拒绝
    for override, exp_reason in [
        ({"user_id": "boss_2"}, "user_mismatch"),
        ({"principal_id": "pr_other"}, "principal_mismatch"),
        ({"message_id": "msg_other"}, "message_id_mismatch"),
        ({"signal_hash": "sig_changed"}, "signal_hash_mismatch"),
        ({"config_version": 3}, "config_version_mismatch"),
        ({"chosen_tier": "standard"}, "chosen_tier_mismatch"),
    ]:
        kwargs = {**common, **override}
        ok, reason = cloud_advisor.verify_and_consume_confirm_token(
            sess,  # type: ignore[arg-type]
            **kwargs,  # type: ignore[arg-type]
            token=tok,
            req_id="req_1",
            now_epoch=now_ts + 10,
        )
        assert not ok, f"期望 {exp_reason}，实际 {reason}"
        assert reason == exp_reason, f"期望 {exp_reason}，实际 {reason}"

    # 5) 首次正确校验通过并核销 nonce；第二次重放同一凭证立即拒
    ok1, r1 = cloud_advisor.verify_and_consume_confirm_token(
        sess,  # type: ignore[arg-type]
        **common,
        token=tok,
        req_id="req_ok_1",
        now_epoch=now_ts + 10,
    )
    assert ok1
    assert r1 == "ok"

    ok2, r2 = cloud_advisor.verify_and_consume_confirm_token(
        sess,  # type: ignore[arg-type]
        **common,
        token=tok,
        req_id="req_ok_2",
        now_epoch=now_ts + 12,
    )
    assert not ok2
    assert r2 == "nonce_replayed"


def test_v170_aad_v2_strict_4_step_delivery_restart_recovery_and_25h_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 AAD v2 防篡改、严格 4 步顺序（①解密→②落库→③ACK→④擦私钥）、重启恢复与 25h 孤儿清扫。"""
    # 本用例使用 httpx.MockTransport 校验交付顺序，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    viewer = _boss_viewer()
    draft = _draft()
    cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=viewer.tenant_id,
        cloud_enabled=True,
        cloud_base_url="https://advisor.example.com",
        instance_id="inst_v170",
        principal_id="pr_v170",
        activated_at="2026-12-08T00:00:00Z",
        allowed_roles=("boss", "admin"),
    )

    # 准备客户端私钥与模拟提交
    events: list[str] = []
    captured_pub_b64: dict[str, str] = {}
    stored_job_row: dict[str, Any] = {}

    class _MockJobSession:
        def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
            sql = str(stmt)
            p = params or {}
            if "INSERT INTO sys_cloud_advisor_jobs" in sql:
                stored_job_row.update(
                    {
                        "job_token_hash": p["h"],
                        "cloud_job_id": p["cjid"],
                        "mode": p["mode"],
                        "status": "running",
                        "actual_tier": "",
                        "settled_credits": 0,
                        "result_payload_json": None,
                        "expires_at": p["exp"],
                    }
                )
            elif "SELECT cloud_job_id, mode, status" in sql:

                class _MapRes:
                    def mappings(self) -> Any:
                        return self

                    def first(self) -> Any:
                        return dict(stored_job_row) if stored_job_row else None

                return _MapRes()
            elif "UPDATE sys_cloud_advisor_jobs SET status = 'ready'" in sql or (
                "UPDATE sys_cloud_advisor_jobs" in sql and "result_payload_json" in sql
            ):
                events.append("step2_persist_plaintext")
                stored_job_row["status"] = "ready"
                stored_job_row["actual_tier"] = p["tier"]
                stored_job_row["settled_credits"] = p["sc"]
                stored_job_row["result_payload_json"] = p["rp"]
            elif "INSERT INTO sys_cloud_advisor_cache" in sql:
                events.append("step2_store_cache")
            elif "acked_at = now()" in sql:
                events.append("step3_mark_acked")
            return _FakeNonceResult(1)

        def flush(self) -> None:
            events.append("step2_flush")

    def _build_v2_envelope(
        pub_b64: str,
        *,
        job_id: str,
        principal_id: str,
        actual_tier: str,
        settled_credits: int,
        tamper_outer_credits: int | None = None,
    ) -> dict[str, Any]:
        c_pub = X25519PublicKey.from_public_bytes(base64.b64decode(pub_b64))
        s_priv = X25519PrivateKey.generate()
        s_pub_b64 = base64.b64encode(s_priv.public_key().public_bytes_raw()).decode("ascii")
        shared = s_priv.exchange(c_pub)
        aes_key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=None, info=cloud_advisor.HKDF_INFO
        ).derive(shared)
        aad = f"zhuoke-v2:{job_id}:{principal_id}:{actual_tier}:{settled_credits}".encode()
        clear = {
            "actual_tier": actual_tier,
            "settled_credits": settled_credits,
            "trigger_source": "user_confirmed",
            "model_tier": "expert_flagship",
            "reply": {
                "headline": "结合 {{F1}} 趋势判断门店动销偏弱",
                "diagnosis_claims": [
                    {
                        "fact_slot": "F1",
                        "stated_direction": "down",
                        "statement": "{{F1}} 呈现回落态势。",
                    },
                    {
                        "fact_slot": "F2",
                        "stated_direction": "up",
                        "statement": "需同步核查 {{F2}} 的上涨原因。",
                    }
                ],
                "root_causes": ["终端铺货后动销转化滞后"],
                "action_plan": [
                    {"action": "聚焦重点失活门店复访", "expected_effect": "推动复购恢复"}
                ],
                "risk_warnings": ["现场原因请以业务员核实为准"],
            },
            "signed_method_constants": {},
            "citations_summary": {"expert_labels": ["渠道诊断专家"]},
        }
        nonce = os.urandom(12)
        ct = AESGCM(aes_key).encrypt(
            nonce, json.dumps(clear, ensure_ascii=False).encode("utf-8"), aad
        )
        return {
            "aad_version": "v2",
            "actual_tier": actual_tier,
            "settled_credits": (
                settled_credits if tamper_outer_credits is None else tamper_outer_credits
            ),
            "ephemeral_server_pubkey_b64": s_pub_b64,
            "nonce_b64": base64.b64encode(nonce).decode("ascii"),
            "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
        }

    def _mock_transport(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/ext/zhuoke/advisor-chat/jobs" and req.method == "POST":
            body = json.loads(req.content.decode("utf-8"))
            assert body["schema_version"] == "2"
            assert body["expected_config_version"] == 4
            assert body["trigger_source"] == "user_confirmed"
            assert body["owner_user_id"].startswith("u_")
            captured_pub_b64["val"] = body["client_x25519_pubkey_b64"]
            return httpx.Response(
                202, json={"job_id": "job_v2_99", "status": "running", "poll_after_ms": 1000}
            )
        if req.url.path == "/v1/ext/zhuoke/advisor-chat/jobs/job_v2_99" and req.method == "GET":
            env = _build_v2_envelope(
                captured_pub_b64["val"],
                job_id="job_v2_99",
                principal_id=cfg.principal_id,
                actual_tier="standard",
                settled_credits=15,
            )
            return httpx.Response(
                200,
                json={
                    "status": "ready",
                    "actual_tier": "standard",
                    "credits_charged": 15,
                    "balance_credits": 1865,
                    "envelope": env,
                },
            )
        if (
            req.url.path == "/v1/ext/zhuoke/advisor-chat/jobs/job_v2_99/ack"
            and req.method == "POST"
        ):
            events.append("step3_http_ack")
            return httpx.Response(200, json={"ok": True, "deleted": True})
        return httpx.Response(404, json={"detail": "not_found"})

    mock_client = httpx.Client(transport=httpx.MockTransport(_mock_transport))
    orig_decrypt = cloud_advisor._decrypt_and_assemble_reply
    orig_erase = cloud_advisor._erase_ephemeral_x25519_key

    def _spy_decrypt(**kw: Any) -> AdvisorChatResponse:
        events.append("step1_decrypt_verify")
        return orig_decrypt(**kw)

    def _spy_erase(*a: Any, **kw: Any) -> None:
        events.append("step4_erase_key")
        return orig_erase(*a, **kw)

    monkeypatch.setattr(cloud_advisor, "_decrypt_and_assemble_reply", _spy_decrypt)
    monkeypatch.setattr(cloud_advisor, "_erase_ephemeral_x25519_key", _spy_erase)

    sess = _MockJobSession()
    sub = cloud_advisor.submit_cloud_advisor_job(
        sess,  # type: ignore[arg-type]
        viewer=viewer,
        cfg=cfg,
        local_draft=draft,
        mode="expert",
        config_dir=tmp_path,
        http_client=mock_client,
        protocol_version="2",
        expected_config_version=4,
        trigger_source="user_confirmed",
        client_js_build="build_abc",
        data_scope_hash="dsh_1",
        signal_hash="sh_1",
        cloud_content_epoch="ep_1",
        data_import_epoch="imp_1",
    )
    tok = sub["job_token"]
    tok_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()

    # 模拟本地服务重启：清空内存 _JOB_CACHE，验证从 0600 文件无缝恢复解密！
    cloud_advisor._JOB_CACHE.clear()
    key_file = cloud_advisor._ephemeral_key_path(viewer.tenant_id, tok_hash, tmp_path)
    ctx_file = cloud_advisor._ephemeral_ctx_path(viewer.tenant_id, tok_hash, tmp_path)
    assert key_file.is_file()
    assert ctx_file.is_file()

    # 先验证 AAD v2 篡改外部 settled_credits 必然触发 AES-GCM 验签失败
    loaded_ctx = cloud_advisor._load_ephemeral_job_context(
        viewer.tenant_id, viewer.user_id, tok_hash, config_dir=tmp_path
    )
    assert loaded_ctx is not None
    tampered_env = _build_v2_envelope(
        captured_pub_b64["val"],
        job_id="job_v2_99",
        principal_id=cfg.principal_id,
        actual_tier="standard",
        settled_credits=15,
        tamper_outer_credits=50,
    )
    with pytest.raises(InvalidTag):
        orig_decrypt(
            ctx=loaded_ctx,
            envelope=tampered_env,
            credits_charged=50,
            balance_credits=1830,
        )

    # 正常轮询：严格按 ①解密→②明文持久化+缓存→③发ACK→④擦除临时私钥 执行
    res = cloud_advisor.poll_cloud_advisor_job(
        sess,  # type: ignore[arg-type]
        viewer=viewer,
        cfg=cfg,
        job_token=tok,
        config_dir=tmp_path,
        http_client=mock_client,
    )
    assert res["status"] == "ready"
    assert res["credits_charged"] == 15
    assert res["actual_tier"] == "standard"
    assert res["acked"] is True
    assert not key_file.exists(), "步骤 ④ 必须彻底擦除临时私钥与上下文"
    assert not ctx_file.exists(), "步骤 ④ 必须彻底擦除临时私钥与上下文"

    idx1 = events.index("step1_decrypt_verify")
    idx2 = events.index("step2_persist_plaintext")
    idx3 = events.index("step3_http_ack")
    idx4 = events.index("step4_erase_key")
    assert idx1 < idx2 < idx3 < idx4, f"交付顺序违例: {events}"

    # 再次轮询同一 job_token：直接返回已持久化明文（即使私钥已删）
    res2 = cloud_advisor.poll_cloud_advisor_job(
        sess,  # type: ignore[arg-type]
        viewer=viewer,
        cfg=cfg,
        job_token=tok,
        config_dir=tmp_path,
        http_client=mock_client,
    )
    assert res2["status"] == "ready"
    assert res2["credits_charged"] == 15

    # 验证 25h 孤儿私钥清扫
    orphan_hash = "a" * 64
    orphan_key = cloud_advisor._ephemeral_key_path(viewer.tenant_id, orphan_hash, tmp_path)
    orphan_key.parent.mkdir(parents=True, exist_ok=True)
    orphan_key.write_bytes(os.urandom(32))
    old_mtime = time.time() - (26 * 3600)
    os.utime(orphan_key, (old_mtime, old_mtime))
    swept = cloud_advisor.sweep_orphan_ephemeral_keys(viewer.tenant_id, config_dir=tmp_path)
    assert swept == 1
    assert not orphan_key.exists()
    mock_client.close()


def test_v170_route_guard_missing_confirm_token_tariff_409_team_busy_and_cap_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """路由层契约：缺凭证 0 云调用、409 改价弹新确认条、429 同事占专家给两选一、封顶转确认条。"""
    # 本用例使用内存 TestClient 与 monkeypatch 校验确认条路由守卫，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    app = create_app()
    client = TestClient(app)
    viewer = _boss_viewer()
    bh = cockpit_assets.get_cockpit_build_hash()
    nonce_sess = _InMemoryNonceSession()

    monkeypatch.setattr(cockpit_routes, "resolve_viewer", lambda *_a, **_kw: viewer)
    monkeypatch.setattr(cockpit_routes, "app_engine", lambda: object())

    @contextlib.contextmanager
    def _fake_session(*_a: Any, **_kw: Any):
        yield nonce_sess

    monkeypatch.setattr(cockpit_routes, "rls_session", _fake_session)
    monkeypatch.setattr(cockpit_routes, "http_readonly_rls_session", _fake_session)
    monkeypatch.setattr(
        cockpit_routes,
        "resolve_filters",
        lambda *_a, **_kw: CockpitFilters(
            period_start="2026-12-01", period_end="2027-01-01", as_of_date="2026-12-08"
        ),
    )

    class _FakePolish:
        diagnosis_snapshot_candidate = None

    monkeypatch.setattr(
        cockpit_routes, "build_advisor_draft", lambda *_a, **_kw: (_draft(), _FakePolish())
    )
    active_cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=viewer.tenant_id,
        cloud_enabled=True,
        cloud_base_url="https://advisor.example.com",
        instance_id="inst_1",
        principal_id="pr_1",
        activated_at="2026-12-08T00:00:00Z",
        allowed_roles=("boss", "admin"),
        per_user_daily_credit_cap=2000,
        last_cloud_config_version=1,
        last_cloud_tariff={
            "standard": 15,
            "expert": 50,
            "economy": 5,
            "per_user_daily_auto_standard_cap": 60,
        },
        last_cloud_capabilities={"protocol_v2": True},
    )
    monkeypatch.setattr(cloud_advisor, "load_cloud_advisor_config", lambda *_a, **_kw: active_cfg)
    monkeypatch.setattr(cloud_advisor, "get_user_daily_credits_used", lambda *_a, **_kw: 0)
    monkeypatch.setattr(cloud_advisor, "get_data_import_epoch", lambda *_a, **_kw: "imp_1")
    monkeypatch.setattr(cloud_advisor, "lookup_cloud_advisor_cache", lambda *_a, **_kw: None)
    cloud_advisor._WALLET_META_CACHE.clear()

    submit_calls: list[dict[str, Any]] = []
    next_submit_behavior: dict[str, Any] = {"mode": "ok"}

    def _fake_submit(*_a: Any, **kw: Any) -> dict[str, Any]:
        submit_calls.append(kw)
        beh = next_submit_behavior["mode"]
        if beh == "tariff_409":
            raise cloud_advisor.CloudAdvisorError(
                "tariff_changed",
                "价目表已更新",
                409,
                {
                    "config_version": 2,
                    "tariff": {"standard": 18, "expert": 60, "economy": 6},
                },
            )
        if beh == "team_busy":
            raise cloud_advisor.CloudAdvisorError(
                "team_expert_busy", "同事正在使用专家深度", 429, {}
            )
        return {"job_token": "tok_ok", "poll_after_ms": 1500}

    monkeypatch.setattr(cloud_advisor, "submit_cloud_advisor_job", _fake_submit)
    monkeypatch.setattr(cloud_advisor, "refund_local_auto_standard_cap", lambda *_a, **_kw: None)

    hdrs = {"X-SMB-CSRF": "1", "X-Cockpit-Build": bh}

    # 1) user_confirmed 缺 confirm_token：严禁调用云端（0 分）
    r_no_tok = client.post(
        "/api/workbench/advisor/chat",
        headers=hdrs,
        json={
            "message": "老店为什么不拿货了怎么破局",
            "trigger_source": "user_confirmed",
            "chosen_tier": "expert",
        },
    )
    assert r_no_tok.status_code == 200
    assert len(submit_calls) == 0
    assert r_no_tok.json()["engine_mode"] == "deterministic"

    # 2) auto_standard 达到个人每日自动封顶时，自动转弹确认条而非静默扣分
    monkeypatch.setattr(
        cloud_advisor, "try_reserve_local_auto_standard_cap", lambda *_a, **_kw: (False, 60)
    )
    r_cap = client.post(
        "/api/workbench/advisor/chat",
        headers=hdrs,
        json={"message": "今天先办哪几件事最要紧，给个处理顺序建议", "advisor_channel": "auto"},
    )
    assert r_cap.status_code == 200
    assert len(submit_calls) == 0
    cta_cap = r_cap.json()["cloud_cta"]
    assert cta_cap["kind"] == "confirm_cloud_diagnosis"
    assert cta_cap["reason"] == "daily_auto_cap_reached"
    assert cta_cap["standard_confirm_token"]

    # 3) 409 tariff_changed 返回新价目确认条（0 扣分）
    next_submit_behavior["mode"] = "tariff_409"
    r_409 = client.post(
        "/api/workbench/advisor/chat",
        headers=hdrs,
        json={
            "message": "今天先办哪几件事最要紧，给个处理顺序建议",
            "trigger_source": "user_confirmed",
            "chosen_tier": "standard",
            "confirm_token": cta_cap["standard_confirm_token"],
            "confirm_message_id": cta_cap["confirm_message_id"],
            "expected_config_version": 1,
        },
    )
    assert r_409.status_code == 200
    cta_409 = r_409.json()["cloud_cta"]
    assert cta_409["kind"] == "tariff_changed"
    assert cta_409["expected_config_version"] == 2
    assert cta_409["tariffs"]["standard"] == 18
    assert cta_409["tariffs"]["expert"] == 60

    # 4) 429 team_expert_busy：不返 active_job_id，提供用日常参谋与 0 分两项选择
    next_submit_behavior["mode"] = "team_busy"
    r_busy = client.post(
        "/api/workbench/advisor/chat",
        headers=hdrs,
        json={
            "message": "今天先办哪几件事最要紧，给个处理顺序建议",
            "trigger_source": "user_confirmed",
            "chosen_tier": "expert",
            "confirm_token": cta_409["expert_confirm_token"],
            "confirm_message_id": cta_409["confirm_message_id"],
            "expected_config_version": 2,
        },
    )
    assert r_busy.status_code == 200
    cta_busy = r_busy.json()["cloud_cta"]
    assert cta_busy["kind"] == "team_expert_busy"
    assert "active_job_id" not in cta_busy
    assert cta_busy["expert_confirm_token"] == ""
    assert cta_busy["standard_confirm_token"]

    # 5) 复审回归：cloud_standard 通道下复杂因果问句（confirm_expert）绝不绕过确认静默自动扣分
    monkeypatch.setattr(
        cloud_advisor, "try_reserve_local_auto_standard_cap", lambda *_a, **_kw: (True, 15)
    )
    calls_before = len(submit_calls)
    r_std_complex = client.post(
        "/api/workbench/advisor/chat",
        headers=hdrs,
        json={"message": "老店为什么不拿货了怎么破局", "advisor_channel": "cloud_standard"},
    )
    assert r_std_complex.status_code == 200
    assert len(submit_calls) == calls_before
    cta_sc = r_std_complex.json()["cloud_cta"]
    assert cta_sc["kind"] == "confirm_cloud_diagnosis"
    assert cta_sc["expert_confirm_token"] == ""
    assert cta_sc["standard_confirm_token"]

    # 6) 复审回归：user_confirmed 缺少 expected_config_version 时必须拒绝扣分
    r_no_ver = client.post(
        "/api/workbench/advisor/chat",
        headers=hdrs,
        json={
            "message": "老店为什么不拿货了怎么破局",
            "trigger_source": "user_confirmed",
            "chosen_tier": "standard",
            "confirm_token": cta_sc["standard_confirm_token"],
            "confirm_message_id": cta_sc["confirm_message_id"],
        },
    )
    assert r_no_ver.status_code == 200
    assert len(submit_calls) == calls_before
    assert r_no_ver.json()["engine_mode"] == "deterministic"


def test_v170_v2_protocol_rejects_silent_aad_v1_downgrade() -> None:
    """复审回归：schema_version=='2' 时若密文仍用旧 v1 AAD 加密，客户端严禁静默降级解密。"""
    c_priv = X25519PrivateKey.generate()
    c_pub = c_priv.public_key()
    s_priv = X25519PrivateKey.generate()
    s_pub_b64 = base64.b64encode(s_priv.public_key().public_bytes_raw()).decode("ascii")
    aes_key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=cloud_advisor.HKDF_INFO
    ).derive(s_priv.exchange(c_pub))
    # 故意用旧版 v1 AAD 加密（不含 actual_tier 与 settled_credits）
    v1_aad = b"zhuoke-v1:zk_downgrade_1:pr_v170"
    nonce = os.urandom(12)
    ct = AESGCM(aes_key).encrypt(
        nonce, json.dumps({"reply": {"headline": "x"}}).encode("utf-8"), v1_aad
    )
    ctx = cloud_advisor._LocalJobContext(
        tenant_id="t_v170_unit",
        owner_user_id="boss_1",
        job_token_hash="h_dg_1",
        cloud_job_id="zk_downgrade_1",
        mode="standard",
        x25519_priv=c_priv,
        packet={"schema_version": "2", "facts": []},
        local_fact_map={},
        local_entity_map={},
        local_draft=_draft(),
        viewer_role="boss",
        expires_at_epoch=time.time() + 60.0,
        principal_id="pr_v170",
    )
    env = {
        "ephemeral_server_pubkey_b64": s_pub_b64,
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
        "actual_tier": "standard",
        "settled_credits": 15,
    }
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_info:
        cloud_advisor._decrypt_and_assemble_reply(
            ctx=ctx, envelope=env, credits_charged=15, balance_credits=1985
        )
    assert exc_info.value.code == "aad_downgrade_rejected"
