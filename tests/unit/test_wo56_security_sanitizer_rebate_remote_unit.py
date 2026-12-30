"""WO-56 纯单元测试：跨岗位脏点脱敏、Webhook 脱敏、Sanitizer/Composer、远端智脑安全硬化。

覆盖审计项：
- Z-P0-01: sanitize_master_dirty_for_role（boss/finance/ops/scm/sales 矩阵）
- Z-P1-09 / Z-P2-10: _MONEY_CONTEXT_RE 占位符穿插防绕过 + Composer sales 强制零出网
- Z-P1-13: sanitize_webhook_error_message（飞书/企微/钉钉完整 URL 与 token 脱敏）
- Z-P1-15: 远端智脑允许域名白名单共享、key_file_ref 路径收口、DNS 固定 IP 传输层、
           异步加密 score_outlets 拒绝明文 result 降级
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from shangmao.auth.viewer import ViewerContext
from shangmao.im.webhooks import sanitize_webhook_error_message
from shangmao.modules.composer import PreparedComposeContext, run_compose_llm_no_db
from shangmao.modules.sanitizer import (
    _MONEY_CONTEXT_RE,
    SanitizationResult,
    _apply_regex_skipping_placeholders,
)
from shangmao.reconcile.master_dirty_checks import (
    DirtyCheckReport,
    DirtyFinding,
    DirtySeverity,
    build_dirty_check_report,
    sanitize_master_dirty_for_role,
)
from shangmao.remote_brain.anonymizer import RemoteBrainResponseError, SessionAnonMap
from shangmao.remote_brain.client import (
    RemoteBrainClient,
    RemoteBrainCredentials,
    RemoteBrainOfflineError,
    RemoteBrainUrlError,
    _RemoteBrainPinnedTransport,
    get_allowed_remote_brain_hosts,
    validate_cloud_base_url,
    validate_remote_brain_key_path,
)


def _sample_dirty_report() -> DirtyCheckReport:
    findings = [
        DirtyFinding(
            check_id="md_05_terminated_rep_orphan_customer",
            severity=DirtySeverity.BLOCKING,
            entity_type="customer",
            entity_key="离职遗留大客户#42",
            detail=(
                "客户 离职遗留大客户 近期有成交/应收"
                "（近期销售 42000 cents、应收 88000 cents），"
                "但历史业务员归属已全部过期，离职业务员遗留无人接管"
            ),
            affected_amount_cents=88_000,
            remediation_action="重新指定接管业务员",
        ),
        DirtyFinding(
            check_id="md_03_unit_price_3x_mismatch",
            severity=DirtySeverity.HIGH,
            entity_type="product",
            entity_key="SKU-MILK",
            detail="SKU-MILK 非赠品单价 1200~4800 cents（4.0 倍），疑似件/箱计价单位混用",
            affected_amount_cents=48_000,
            remediation_action="核对件箱单位",
        ),
        DirtyFinding(
            check_id="md_07_missing_payment_term_or_role",
            severity=DirtySeverity.MEDIUM,
            entity_type="customer",
            entity_key="离职遗留大客户#42",
            detail="活跃客户 离职遗留大客户 缺 payment_term_days",
            affected_amount_cents=88_000,
            remediation_action="补齐账期",
        ),
    ]
    return build_dirty_check_report(
        findings,
        disclosures=["示例披露：涉及金额 88000 cents / ¥880.00"],
    )


def test_zp0_01_sanitize_master_dirty_for_role_matrix() -> None:
    report = _sample_dirty_report()

    # boss / finance / admin 保留原始明细与金额
    for fin_role in ("boss", "finance", "admin"):
        kept = sanitize_master_dirty_for_role(report, fin_role)
        assert kept is report
        assert kept.todo_ranked[0].affected_amount_cents == 88_000
        assert "88000 cents" in kept.todo_ranked[0].detail

    # ops：保留排障客户名，彻底剥离销售/应收/单价金额，清零 affected_amount_cents
    ops_rep = sanitize_master_dirty_for_role(report, "ops")
    assert ops_rep.todo_ranked[0].check_id == "md_05_terminated_rep_orphan_customer"
    assert "离职遗留大客户" in ops_rep.todo_ranked[0].detail
    for f in (*ops_rep.findings, *ops_rep.todo_ranked):
        assert f.affected_amount_cents == 0
        for forbidden in ("近期销售", "应收", "42000", "88000", "1200~4800", "cents", "¥"):
            assert forbidden not in f.detail, f"ops detail 泄漏 {forbidden!r}: {f.detail}"
    for d in ops_rep.disclosures:
        assert "88000" not in d
        assert "¥880.00" not in d

    # scm：同时剥离客户明细与全部财务金额
    scm_rep = sanitize_master_dirty_for_role(report, "scm")
    for f in (*scm_rep.findings, *scm_rep.todo_ranked):
        assert f.affected_amount_cents == 0
        assert "离职遗留大客户" not in f.detail
        assert "离职遗留大客户" not in f.entity_key
        for forbidden in ("近期销售", "应收", "42000", "88000", "1200~4800", "cents", "¥"):
            assert forbidden not in f.detail, f"scm detail 泄漏 {forbidden!r}: {f.detail}"

    # sales / 未知角色：按最严非财务口径剥离财务金额
    for restricted_role in ("sales", "unknown_role"):
        res = sanitize_master_dirty_for_role(report, restricted_role)
        for f in (*res.findings, *res.todo_ranked):
            assert f.affected_amount_cents == 0
            for forbidden in ("近期销售", "应收", "42000", "88000", "cents", "¥"):
                assert forbidden not in f.detail


def test_zp1_13_sanitize_webhook_error_message_masks_all_tokens() -> None:
    feishu_url = "https://open.feishu.cn/open-apis/bot/v2/hook/feishutoken99999"
    wecom_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecomsecretkey12345"
    ding_url = (
        "https://oapi.dingtalk.com/robot/send"
        "?access_token=dingsecret987654321&timestamp=1700000000&sign=sigsecret998877"
    )

    msg1 = sanitize_webhook_error_message(
        f"ConnectError: connect failed url={feishu_url}", webhook_url=feishu_url
    )
    assert "feishutoken99999" not in msg1
    assert "open.feishu.cn" in msg1
    assert "***" in msg1

    msg2 = sanitize_webhook_error_message(
        f"ReadTimeout while posting to {wecom_url}", webhook_url=wecom_url
    )
    assert "wecomsecretkey12345" not in msg2
    assert "***" in msg2

    msg3 = sanitize_webhook_error_message(
        f"HTTP error for {ding_url} token=rawtoken123456", webhook_url=ding_url
    )
    assert "dingsecret987654321" not in msg3
    assert "sigsecret998877" not in msg3
    assert "rawtoken123456" not in msg3


def test_zp1_09_money_context_with_intervening_placeholder_does_not_leak_or_corrupt() -> None:
    counters: dict[str, int] = {}
    token_map: dict[str, str] = {}

    # 实体占位符夹在关键词与数字中间 -> 必须掩码 32.8 且保留 ⟦P1⟧ 完整
    out1, cnt1 = _apply_regex_skipping_placeholders(
        "进价是⟦P1⟧32.8", "AMT", _MONEY_CONTEXT_RE, True, counters, token_map
    )
    assert out1 == "进价是⟦P1⟧⟦AMT1⟧"
    assert cnt1 == 1
    assert "32.8" not in out1

    # 仅有占位符没有后续数字 -> 绝不破坏 ⟦P1⟧ 内部的 1
    out2, cnt2 = _apply_regex_skipping_placeholders(
        "进价是⟦P1⟧", "AMT", _MONEY_CONTEXT_RE, True, counters, token_map
    )
    assert out2 == "进价是⟦P1⟧"
    assert cnt2 == 0


def test_zp2_10_composer_sales_role_forced_offline_zero_egress() -> None:
    class _ForbiddenGateway:
        def chat(self, *args: Any, **kwargs: Any) -> str:
            raise AssertionError("sales 角色禁止向外部 LLMGateway 发起任何调用")

    sales_viewer = ViewerContext(tenant_id="t-1", user_id="rep-1", role="sales", is_demo=False)
    ctx = PreparedComposeContext(
        prompt="做一个客户看板",
        clarifications={},
        base_spec=None,
        prefer_offline=False,
        sanitization=SanitizationResult(redacted_text="做一个客户看板"),
        egress_blocked=False,
        redacted_prompt="做一个客户看板",
    )
    res = run_compose_llm_no_db(ctx, sales_viewer, gateway=_ForbiddenGateway())  # type: ignore[arg-type]
    assert res.use_offline_fallback is True
    assert "业务员" in res.fallback_notice


def test_zp1_15_remote_brain_allowlist_and_key_path_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) 白名单共享 SMB_ADVISOR_ALLOWED_HOSTS，且 SMB_REMOTE_BRAIN_ALLOWED_HOSTS 优先
    monkeypatch.delenv("SMB_REMOTE_BRAIN_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("SMB_ADVISOR_ALLOWED_HOSTS", "advisor.example.com")
    assert get_allowed_remote_brain_hosts() == ("advisor.example.com",)
    with pytest.raises(RemoteBrainUrlError, match="白名单"):
        validate_cloud_base_url("https://brain.example.com")
    assert (
        validate_cloud_base_url("https://advisor.example.com/") == "https://advisor.example.com"
    )

    monkeypatch.setenv("SMB_REMOTE_BRAIN_ALLOWED_HOSTS", "brain.example.com")
    assert get_allowed_remote_brain_hosts() == ("brain.example.com",)
    assert validate_cloud_base_url("https://brain.example.com") == "https://brain.example.com"

    # 2) key_file_ref 路径穿越、符号链接与目录越界拦截
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    outside = tmp_path / "outside.key"
    outside.write_bytes(b"k")
    link_inside = cfg / "keys" / "evil.key"
    link_inside.parent.mkdir(parents=True)

    with pytest.raises(RemoteBrainUrlError, match="穿越"):
        validate_remote_brain_key_path(str(cfg / "keys" / ".." / "outside.key"), config_dir=cfg)
    with pytest.raises(RemoteBrainUrlError, match="越界"):
        validate_remote_brain_key_path(str(outside), config_dir=cfg)

    valid_key = cfg / "keys" / "t1_remote_brain_ed25519.key"
    assert validate_remote_brain_key_path(str(valid_key), config_dir=cfg) == valid_key.resolve()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink 专项")
def test_zp1_15_remote_brain_key_path_rejects_symlink(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    outside = tmp_path / "outside.key"
    outside.write_bytes(b"k")
    link_inside = cfg / "keys" / "evil.key"
    link_inside.parent.mkdir(parents=True)
    os.symlink(outside, link_inside)
    with pytest.raises(RemoteBrainUrlError, match="符号链接"):
        validate_remote_brain_key_path(str(link_inside), config_dir=cfg)


def test_zp1_15_pinned_transport_pins_ip_sni_and_blocks_redirects() -> None:
    captured: list[httpx.Request] = []

    def _ok_inner(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, json={"ok": True})

    tr = _RemoteBrainPinnedTransport(
        pinned_ip="93.184.216.34",
        original_host="brain.example.com",
        original_port=443,
        inner_transport=httpx.MockTransport(_ok_inner),
    )
    with httpx.Client(transport=tr) as cli:
        resp = cli.get("https://brain.example.com/v1/brain/capabilities")
        assert resp.status_code == 200
        assert len(captured) == 1
        assert captured[0].url.host == "93.184.216.34"
        assert captured[0].headers["host"] == "brain.example.com"
        assert captured[0].extensions.get("sni_hostname") == b"brain.example.com"

        with pytest.raises(RemoteBrainOfflineError, match="固定主机不符"):
            cli.get("https://evil.example.com/v1/brain/capabilities")

    tr_redir = _RemoteBrainPinnedTransport(
        pinned_ip="93.184.216.34",
        original_host="brain.example.com",
        original_port=443,
        inner_transport=httpx.MockTransport(
            lambda _req: httpx.Response(302, headers={"Location": "http://127.0.0.1/"})
        ),
    )
    with httpx.Client(transport=tr_redir) as cli, pytest.raises(
        RemoteBrainOfflineError, match="3xx"
    ):
        cli.get("https://brain.example.com/v1/brain/capabilities")


def test_zp1_15_async_score_outlets_forbids_plaintext_downgrade_and_accepts_x25519(
    tmp_path: Path,
) -> None:
    key_path = tmp_path / "keys" / "rb.key"
    anon = SessionAnonMap()
    store_id = anon.register_store(1, "示例门店")
    sku_id = anon.register_sku(100, "瓶装水500ml")
    payload: dict[str, Any] = {
        "contract_version": "1.0",
        "tenant_industry_family": "fmcg_comprehensive",
        "as_of_date": "2026-12-15",
        "has_amap_priors": False,
        "focus_sku_ids": [sku_id],
        "grids": [],
        "products": [
            {
                "anon_sku_id": sku_id,
                "std_category": "packaged_water",
                "anon_brand_series": "B_001",
                "pack_tier": "unknown",
                "channel_scope": "all_channels",
                "attr_tags": [],
                "stock_state": "available",
                "has_active_promo": False,
                "promo_days_left": None,
            }
        ],
        "stores": [
            {
                "anon_store_id": store_id,
                "anon_grid_id": None,
                "format_code": "mini_mart",
                "chain_signal": "independent",
                "has_cooler": True,
                "has_freezer": None,
                "credit_blocked": False,
                "obs_60d_complete": True,
                "obs_90d_complete": True,
                "monthly_sales_quantile": 0.5,
                "active_sku_count_60d": 3,
                "hist_category_share": {},
            }
        ],
        "store_sku_facts": [],
        "prospects": [],
    }

    # 1) 云端返回明文 result（无 encrypted_result）-> 必须拒绝降级
    def _plaintext_downgrade_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(202, json={"job_id": "j_plain"})
        return httpx.Response(200, json={"status": "completed", "result": {"prospects": []}})

    cli_plain = RemoteBrainClient(
        tenant_id="t_rb",
        config_dir=tmp_path,
        credentials=RemoteBrainCredentials(
            base_url="https://brain.example.invalid", instance_id="inst_1", key_path=key_path
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(_plaintext_downgrade_handler)),
        async_poll_timeout_seconds=10.0,
    )
    with pytest.raises(RemoteBrainResponseError, match="拒绝明文 result 降级"):
        cli_plain.score_outlets(payload, anon_map=anon, force_async_encrypted=True)

    # 2) 云端返回合法 X25519 密文信封 -> 解密成功
    captured_pub: list[bytes] = []

    def _encrypted_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            import gzip

            raw = gzip.decompress(req.content)
            body = json.loads(raw.decode("utf-8"))
            captured_pub.append(base64.b64decode(body["result_encryption_pubkey_b64"]))
            return httpx.Response(202, json={"job_id": "j_enc"})
        srv_priv = X25519PrivateKey.generate()
        srv_pub_raw = srv_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        cli_pub = X25519PublicKey.from_public_bytes(captured_pub[0])
        shared = srv_priv.exchange(cli_pub)
        aes_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=b"shangmao-brain-cloud-job-v1",
        ).derive(shared)
        nonce = b"\x01" * 12
        ct = AESGCM(aes_key).encrypt(
            nonce, json.dumps({"prospects": []}).encode("utf-8"), srv_pub_raw
        )
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "encrypted_result": {
                    "ephemeral_server_pubkey_b64": base64.b64encode(srv_pub_raw).decode("ascii"),
                    "nonce_b64": base64.b64encode(nonce).decode("ascii"),
                    "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
                },
            },
        )

    cli_enc = RemoteBrainClient(
        tenant_id="t_rb",
        config_dir=tmp_path,
        credentials=RemoteBrainCredentials(
            base_url="https://brain.example.invalid", instance_id="inst_1", key_path=key_path
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(_encrypted_handler)),
        async_poll_timeout_seconds=10.0,
    )
    out = cli_enc.score_outlets(payload, anon_map=anon, force_async_encrypted=True)
    assert out == {"prospects": []}
