"""啄客AI 云端专家智囊团与客户自配模型（BYOK）安全护栏、SSRF 矩阵、MCP 零耦合与清单验签单元测试。"""

from __future__ import annotations

import ast
import base64
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric, AdvisorSignal
from shangmao.updater.trust import (
    SignatureVerificationError,
    canonical_json_bytes,
    generate_ed25519_keypair,
    sign_ed25519,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_viewer(**overrides) -> ViewerContext:
    defaults = {
        "tenant_id": "t_test_01",
        "user_id": "u_boss_1",
        "role": "boss",
        "display_name": "测试老板",
        "is_demo": False,
        "auth_method": "session",
        "read_only_token": False,
    }
    defaults.update(overrides)
    return ViewerContext(**defaults)


def _make_draft(intent: str = "overview") -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent=intent,
        intent_label="经营总览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply="本期核心销售额同比下滑 12.5%，重点门店开单下滑明显。",
        metrics=[
            AdvisorMetric(
                label="销售额同比", value="¥128.40万", sub="同比 -12.5%",
                signal=AdvisorSignal(
                    code="revenue_yoy", denominator="baseline_net_sales", delta=-12.5,
                    entity=("STORE", "某连锁超市A店"),
                ),
            ),
            AdvisorMetric(label="活跃门店占比", value="86%", sub="可见范围"),
        ],
        bullets=["建议重点核查核心网点动销变化。"],
    )


# ==============================================================================
# 1. MCP / WorkBuddy 物理零耦合 AST 断言 + 6 条件门禁
# ==============================================================================


def test_mcp_zero_import_of_cloud_advisor_and_strict_6_condition_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 本用例使用内存夹具校验 6 项资格门禁，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    mcp_dir = _REPO_ROOT / "src" / "shangmao" / "mcp"
    for py_file in mcp_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "cloud_advisor" not in alias.name, (
                        f"MCP 严禁导入 cloud_advisor: {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert "cloud_advisor" not in mod, f"MCP 严禁导入 cloud_advisor: {py_file}"

    # 锁定 _LOCAL_ONLY_INTENTS 与 _OUTBOUND_FORBIDDEN_WORDS_RE 不被弱化
    assert {
        "margin_waterfall",
        "expenses",
        "safety_floor",
        "inventory_expiry",
        "growth_meta_diagnosis",
    } <= set(ai_advisor._LOCAL_ONLY_INTENTS)
    assert ai_advisor._OUTBOUND_FORBIDDEN_WORDS_RE.search("毛利")
    assert ai_advisor._OUTBOUND_FORBIDDEN_WORDS_RE.search("进价")
    assert ai_advisor._OUTBOUND_FORBIDDEN_WORDS_RE.search("返利")

    cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id="t_test_01",
        cloud_enabled=True,
        cloud_base_url="https://advisor.example.com",
        instance_id="inst_abc123456789",
        principal_id="pr_abc12345",
        cloud_sensitive_signal_waiver=False,
        allowed_roles=("boss", "admin"),
        per_user_daily_credit_cap=200,
    )

    # 全部拒绝场景
    deny_cases = [
        (_make_viewer(is_demo=True), "boss", False, "overview", 0, "demo_forbidden"),
        (_make_viewer(auth_method="api_token"), "boss", False, "overview", 0, "session_required"),
        (_make_viewer(read_only_token=True), "boss", False, "overview", 0, "session_required"),
        (_make_viewer(role="sales"), "boss", True, "overview", 0, "lens_switched_forbidden"),
        (_make_viewer(role="finance"), "finance", False, "overview", 0, "role_not_allowed"),
        (_make_viewer(), "boss", False, "margin_waterfall", 0, "local_only_intent_blocked"),
        (_make_viewer(), "boss", False, "inventory_expiry", 0, "local_only_intent_blocked"),
        (_make_viewer(), "boss", False, "overview", 180, "daily_cap_exceeded"),
    ]
    for viewer, auth_role, switched, intent, used, expected_code in deny_cases:
        ok, code, _ = cloud_advisor.evaluate_cloud_advisor_eligibility(
            viewer=viewer,
            authenticated_role=auth_role,
            lens_switched=switched,
            cfg=cfg,
            mode="expert",
            daily_used=used,
            intent=intent,
        )
        assert not ok
        assert code == expected_code

    # 老板显式开启 waiver 后允许脱敏比例信号通过
    cfg_waived = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id="t_test_01",
        cloud_enabled=True,
        cloud_base_url="https://advisor.example.com",
        instance_id="inst_abc123456789",
        principal_id="pr_abc12345",
        cloud_sensitive_signal_waiver=True,
        allowed_roles=("boss", "admin"),
        per_user_daily_credit_cap=200,
    )
    ok_w, code_w, _ = cloud_advisor.evaluate_cloud_advisor_eligibility(
        viewer=_make_viewer(),
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg_waived,
        mode="expert",
        daily_used=0,
        intent="margin_waterfall",
    )
    assert ok_w
    assert code_w == "ok"


# ==============================================================================
# 2. SSRF 零盲区防线矩阵 + DNS Rebinding + 302 跳转拦截 + Ollama 指纹验证
# ==============================================================================


def test_ssrf_defense_matrix_dns_rebinding_redirect_and_ollama_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 本用例使用内存夹具校验 SSRF 与 DNS Rebinding 防护，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    blocked_urls = [
        ("http://169.254.169.254/latest/meta-data", False),
        ("https://169.254.169.254", False),
        ("https://10.0.0.1/v1", False),
        ("https://172.16.0.5/v1", False),
        ("https://192.168.1.1/v1", False),
        ("https://100.64.0.10/v1", False),  # CGNAT
        ("https://127.0.0.1/v1", False),
        ("https://[::1]/v1", False),
        ("https://[::ffff:127.0.0.1]/v1", False),
        ("http://127.0.0.1:5432", True),  # 非 11434 本机端口绝不豁免！
        ("http://127.0.0.1:5433", True),
        ("http://127.0.0.1:6379", True),
        ("http://localhost:11434", True),  # 拒绝 localhost DNS 歧义
        ("http://127.0.0.1:11434", False),  # 未开启 allow_local_ollama 拒绝
        ("https://user:pass@api.deepseek.com/v1", False),
        ("http://api.deepseek.com/v1", False),
    ]
    for url, allow_ollama in blocked_urls:
        with pytest.raises(cloud_advisor.CloudAdvisorError):
            cloud_advisor.validate_and_pin_endpoint(
                url, allow_local_ollama=allow_ollama, zero_egress=False
            )

    # DNS Rebinding：域名解析到内网 IP 10.0.0.8 立即拒绝
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_reb:
        cloud_advisor.validate_and_pin_endpoint(
            "https://rebind.evil.test/v1",
            zero_egress=False,
            resolver=lambda _h, _p: [ip_address("10.0.0.8")],
        )
    assert exc_reb.value.code == "dns_rebind_blocked"

    # TUN Fake-IP（RFC 2544 198.18.0.0/15 与 RFC 5180 2001:2::/48）回归：
    # 公网域名经本机 Clash/Mihomo/Surge 透明代理放行，字面量 IP 与内网/ULA 地址仍严禁
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_lit_fake:
        cloud_advisor.validate_and_pin_endpoint("https://198.18.0.70/v1", zero_egress=False)
    assert exc_lit_fake.value.code == "private_ip_blocked"

    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_lit_fake6:
        cloud_advisor.validate_and_pin_endpoint("https://[2001:2::1a]/v1", zero_egress=False)
    assert exc_lit_fake6.value.code == "private_ip_blocked"

    norm_tun, pin_tun, host_tun, port_tun, is_oll_tun = cloud_advisor.validate_and_pin_endpoint(
        "https://advisor.example.com",
        zero_egress=False,
        allowed_hosts=("advisor.example.com",),
        resolver=lambda _h, _p: [ip_address("2001:2::1a"), ip_address("198.18.0.70")],
    )
    assert (
        norm_tun == "https://advisor.example.com"
    )
    assert (
        pin_tun == "198.18.0.70"
    )
    assert (
        host_tun == "advisor.example.com"
    )
    assert (
        port_tun == 443
    )
    assert (
        not is_oll_tun
    )

    # 允许本机透明代理双栈 Fake-IP（IPv4 RFC 2544 + IPv6 RFC 5180 2001:2::/48），
    # 且严格保留 allowed_hosts 白名单与原始 SNI 域名校验
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_non_wl_v6:
        cloud_advisor.validate_and_pin_endpoint(
            "https://evil-untrusted.example.com",
            zero_egress=False,
            allowed_hosts=("advisor.example.com",),
            resolver=lambda _h, _p: [ip_address("2001:2::1a")],
        )
    assert exc_non_wl_v6.value.code == "host_not_allowed"

    captured_ext: dict[str, bytes] = {}

    def _capture_sni(req: httpx.Request) -> httpx.Response:
        sni = req.extensions.get("sni_hostname")
        if isinstance(sni, bytes):
            captured_ext["sni"] = sni
        return httpx.Response(200, json={"ok": True})

    tun_transport = cloud_advisor.SafePinnedHttpTransport(
        pinned_ip="2001:2::1a",
        original_host="advisor.example.com",
        original_port=443,
        inner_transport=httpx.MockTransport(_capture_sni),
    )
    with httpx.Client(transport=tun_transport, follow_redirects=False) as cl_tun:
        r_tun = cl_tun.get("https://advisor.example.com/v1/ext/zhuoke/wallet")
        assert r_tun.status_code == 200
    assert captured_ext.get("sni") == b"advisor.example.com"

    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_ula_rebind:
        cloud_advisor.validate_and_pin_endpoint(
            "https://advisor.example.com",
            zero_egress=False,
            allowed_hosts=("advisor.example.com",),
            resolver=lambda _h, _p: [ip_address("198.18.0.70"), ip_address("fc00::1")],
        )
    assert exc_ula_rebind.value.code == "dns_rebind_blocked"

    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_tun_rebind:
        cloud_advisor.validate_and_pin_endpoint(
            "https://advisor.example.com",
            zero_egress=False,
            allowed_hosts=("advisor.example.com",),
            resolver=lambda _h, _p: [ip_address("198.18.0.70"), ip_address("169.254.169.254")],
        )
    assert exc_tun_rebind.value.code == "dns_rebind_blocked"

    # SMB_ZERO_EGRESS 下连本机 Ollama 也默认阻断，除非显式 allow_loopback_under_zero_egress=True
    with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_ze:
        cloud_advisor.validate_and_pin_endpoint(
            "http://127.0.0.1:11434",
            allow_local_ollama=True,
            zero_egress=True,
            allow_loopback_under_zero_egress=False,
        )
    assert exc_ze.value.code == "zero_egress_blocked"
    norm_oll, pin_oll, _, port_oll, is_oll = cloud_advisor.validate_and_pin_endpoint(
        "http://127.0.0.1:11434",
        allow_local_ollama=True,
        zero_egress=True,
        allow_loopback_under_zero_egress=True,
    )
    assert (
        norm_oll == "http://127.0.0.1:11434"
    )
    assert (
        pin_oll == "127.0.0.1"
    )
    assert (
        port_oll == 11434
    )
    assert is_oll

    # SafePinnedHttpTransport 拦截 302 重定向跳转
    mock_302 = httpx.MockTransport(
        lambda _req: httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
    )
    pinned = cloud_advisor.SafePinnedHttpTransport(
        pinned_ip="93.184.216.34",
        original_host="api.example.com",
        original_port=443,
        inner_transport=mock_302,
    )
    with httpx.Client(transport=pinned, follow_redirects=False) as cl:
        with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_redir:
            cl.get("https://api.example.com/v1/chat/completions")
        assert exc_redir.value.code == "redirect_blocked"

    # Ollama 指纹测试：非 Ollama 响应（无 models 数组）返回 ok=False 且不回显内网响应体
    fake_non_ollama = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"internal_secret": "do-not-echo"})
        )
    )
    res_bad = cloud_advisor.test_byok_connection(
        tenant_id="t_1",
        base_url="http://127.0.0.1:11434",
        model="qwen2.5:14b",
        allow_local_ollama=True,
        http_client=fake_non_ollama,
    )
    assert res_bad["ok"] is False
    assert "do-not-echo" not in res_bad["message"]

    good_ollama = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
        )
    )
    res_ok = cloud_advisor.test_byok_connection(
        tenant_id="t_1",
        base_url="http://127.0.0.1:11434",
        model="qwen2.5:14b",
        allow_local_ollama=True,
        http_client=good_ollama,
    )
    assert res_ok["ok"] is True


# ==============================================================================
# 3. 租户级 BYOK 密钥 0o600 隔离落盘（永不写 runtime.env / os.environ）
# ==============================================================================


def test_per_tenant_byok_secret_isolation_and_permissions(tmp_path: Path) -> None:
    env_before = dict(os.environ)
    fp_a = cloud_advisor.write_tenant_byok_secret(
        "tenant_alpha", api_key="sk-test-alpha-11112222", config_dir=tmp_path
    )
    fp_b = cloud_advisor.write_tenant_byok_secret(
        "tenant_beta", api_key="sk-test-beta-99998888", config_dir=tmp_path
    )
    assert fp_a == "****2222"
    assert fp_b == "****8888"
    assert (
        cloud_advisor.read_tenant_byok_secret("tenant_alpha", config_dir=tmp_path)
        == "sk-test-alpha-11112222"
    )
    assert (
        cloud_advisor.read_tenant_byok_secret("tenant_beta", config_dir=tmp_path)
        == "sk-test-beta-99998888"
    )
    assert not (tmp_path / "runtime.env").exists()
    assert dict(os.environ) == env_before

    # 权限必须严格 0o600
    f_a = tmp_path / "byok" / "tenant_alpha.json"
    if os.name != "nt":
        assert (stat.S_IMODE(os.lstat(f_a).st_mode) & 0o077) == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink 专项")
def test_per_tenant_byok_secret_rejects_symlink(tmp_path: Path) -> None:
    cloud_advisor.write_tenant_byok_secret(
        "tenant_alpha", api_key="sk-test-alpha-11112222", config_dir=tmp_path
    )
    f_a = tmp_path / "byok" / "tenant_alpha.json"
    sym = tmp_path / "byok" / "tenant_evil.json"
    sym.symlink_to(f_a)
    with pytest.raises(cloud_advisor.CloudAdvisorError):
        cloud_advisor.read_tenant_byok_secret("tenant_evil", config_dir=tmp_path)


# ==============================================================================
# 4. 独立 Ed25519 渠道清单验签 + 离线 SVG 二维码 + 失败隔离
# ==============================================================================


def test_independent_signed_channel_manifest_and_offline_qr() -> None:
    priv_b64, pub_b64 = generate_ed25519_keypair()
    now = datetime.now(UTC)
    payload = {
        "schema_version": "1",
        "key_id": "test-adv-k1",
        "cloud_base_url": "https://advisor.example.org",
        "wechat_display_name": "新经销官方客服",
        "wechat_qr_text": "https://u.wechat.com/example-lead-qr-token",
        "promo_headline": "免费领取 2,000 积分专家智囊团",
        "promo_subtext": "加官方微信领码开通",
        "initial_free_credits": 2000,
        "published_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    sig_b64 = sign_ed25519(canonical_json_bytes(payload), priv_b64)
    verified = cloud_advisor.parse_and_verify_channel_manifest(
        payload, sig_b64, extra_pubkeys={"test-adv-k1": pub_b64}
    )
    assert verified["verified"] is True
    assert verified["cloud_base_url"] == "https://advisor.example.org"
    assert verified["wechat_qr_data_uri"].startswith("data:image/svg+xml;base64,")

    # 篡改后验签失败（Fail-Closed）
    tampered = dict(payload, wechat_qr_text="https://evil.example/phish")
    with pytest.raises(SignatureVerificationError):
        cloud_advisor.parse_and_verify_channel_manifest(
            tampered, sig_b64, extra_pubkeys={"test-adv-k1": pub_b64}
        )

    # 拉取损坏清单时静默回退默认文案，绝不抛异常影响主流程/updater
    broken_http = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="boom"))
    )
    fb = cloud_advisor.load_advisor_channel_promo(
        manifest_url="https://advisor.example.org/advisor-channel-manifest.json",
        http_client=broken_http,
    )
    assert fb["verified"] is False
    assert fb["initial_free_credits"] == 2000


# ==============================================================================
# 5. 封闭信号包零泄密 + X25519 解密 + 确定性占位符回填 + 本地纵深复检回退
# ==============================================================================


def test_signal_packet_zero_leak_x25519_decrypt_and_local_defense_fallback() -> None:
    draft = _make_draft("overview")
    packet, x_priv, fact_map, entity_map = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft, viewer_role="boss", mode="expert"
    )
    wire = json.dumps(packet, ensure_ascii=False)
    assert "¥" not in wire
    assert "128.40" not in wire
    assert "某连锁超市A店" not in wire
    assert len(packet["signal_facts"]) == 2
    assert packet["signal_facts"][0]["direction"] == "down"

    def _encrypt(clear_obj: dict, job_id: str) -> dict[str, str]:
        srv_priv = X25519PrivateKey.generate()
        c_pub = X25519PublicKey.from_public_bytes(
            base64.b64decode(packet["client_x25519_pubkey_b64"])
        )
        key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=None, info=cloud_advisor.HKDF_INFO
        ).derive(srv_priv.exchange(c_pub))
        nonce = os.urandom(12)
        ct = AESGCM(key).encrypt(
            nonce,
            json.dumps(clear_obj, ensure_ascii=False).encode("utf-8"),
            f"zhuoke-v1:{job_id}".encode(),
        )
        return {
            "ephemeral_server_pubkey_b64": base64.b64encode(
                srv_priv.public_key().public_bytes_raw()
            ).decode("ascii"),
            "nonce_b64": base64.b64encode(nonce).decode("ascii"),
            "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
        }

    ctx = cloud_advisor._LocalJobContext(
        tenant_id="t_test_01",
        owner_user_id="u_boss_1",
        job_token_hash="a" * 64,
        cloud_job_id="zkjob_test_001",
        mode="expert",
        x25519_priv=x_priv,
        packet=packet,
        local_fact_map=fact_map,
        local_entity_map=entity_map,
        local_draft=draft,
        viewer_role="boss",
        expires_at_epoch=datetime.now(UTC).timestamp() + 300,
    )
    etok = next(iter(entity_map.keys()))
    good_clear = {
        "mode_executed": "expert",
        "model_tier": "claude_sonnet",
        "reply": {
            "headline": "重点网点承压需快速稳盘",
            "diagnosis_claims": [
                {
                    "fact_slot": "F1",
                    "stated_direction": "down",
                    "statement": f"结合 {{{{F1}}}} 与 {{{{{etok}}}}} 可见核心下滑。",
                }
            ],
            "root_causes": ["参考基准 {{M1}}，建议清理尾部滞销库存。"],
            "action_plan": [
                {
                    "priority": "high",
                    "action": f"优先拜访 {{{{{etok}}}}}",
                    "expected_effect": "恢复复购",
                }
            ],
            "risk_warnings": ["请以本机台账明细复核。"],
            "followups": [],
        },
        "signed_method_constants": {"M1": {"label": "健康周转周期", "value": "不超过30天"}},
        "citations_summary": {
            "law_count": 1,
            "expert_labels": ["华东渠道顾问"],
            "skill_applied": True,
            "skill_display_name": "动销排查法",
        },
    }
    resp = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx,
        envelope=_encrypt(good_clear, "zkjob_test_001"),
        credits_charged=50,
        balance_credits=1950,
    )
    assert resp.engine_mode == "cloud_expert_verified"
    assert "¥128.40万" in resp.reply
    assert "某连锁超市A店" in resp.reply
    assert any("不超过30天" in b for b in resp.bullets)

    # 本地纵深复检（R4 P2-B）：若云端解密结果出现裸数字，优雅回退本机确定性草稿
    tainted_clear = json.loads(json.dumps(good_clear))
    tainted_clear["reply"]["headline"] = "销量暴跌 88% 赶紧清仓"
    fb_resp = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx,
        envelope=_encrypt(tainted_clear, "zkjob_test_001"),
        credits_charged=50,
        balance_credits=1950,
    )
    assert fb_resp.engine_mode == "deterministic"
    assert "88%" not in fb_resp.reply


def test_infer_direction_prefers_signed_delta_over_unsigned_rate() -> None:
    """回归：毛利率 14.2% 较上月 -1.8pct 必须判为 down，不可误把无符号 14.2% 判为 up。"""
    assert cloud_advisor._infer_direction_and_band("毛利率 14.2% 较上月 -1.8pct") == (
        "down",
        "moderate",
    )
    assert cloud_advisor._infer_direction_and_band("销售额同比 ¥128.40万 同比 -12.5%") == (
        "down",
        "moderate",
    )
    assert cloud_advisor._infer_direction_and_band("毛利率 14.2%") == ("neutral", "normal")
    assert cloud_advisor._infer_direction_and_band("营收环比 +18.6%") == ("up", "sharp")

