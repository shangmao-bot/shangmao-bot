"""WO-64：会员信任根隔离、抗时钟回拨与远端专家 MCP 安全加固单元测试。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from shangmao.api import cloud_advisor as CA
from shangmao.api import expert_membership_mcp as M
from shangmao.api.cloud_advisor import CloudAdvisorConfigRow, CloudAdvisorError
from shangmao.auth.viewer import ViewerContext
from shangmao.updater import trust as updater_trust
from shangmao.updater.trust import (
    OFFICIAL_DEFAULT_KEY_ID,
    OFFICIAL_MEMBERSHIP_KEY_ID,
    SignatureVerificationError,
    generate_ed25519_keypair,
    resolve_trusted_pubkeys,
    sign_ed25519,
    verify_ed25519_signature,
)

pytestmark = pytest.mark.unit

TID = "t_wo64_unit"
SH_TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=SH_TZ)
REMOTE_BASE = "https://expert-mcp.example.com"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "SMB_ZERO_EGRESS",
        "SMB_EXTRA_TRUSTED_PUBKEY",
        "SMB_ADVISOR_CLOUD_BASE_URL",
        "SMB_ADVISOR_MANIFEST_URL",
        "SMB_ADVISOR_ALLOWED_HOSTS",
    ):
        monkeypatch.delenv(key, raising=False)


def _pub_b64(priv: Ed25519PrivateKey) -> str:
    raw = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def _install_membership_key(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Ed25519PrivateKey, str]:
    priv = Ed25519PrivateKey.generate()
    pub_b64 = _pub_b64(priv)
    monkeypatch.setitem(
        updater_trust.OFFICIAL_TRUSTED_PUBKEYS, OFFICIAL_MEMBERSHIP_KEY_ID, pub_b64
    )
    return priv, pub_b64


def _make_ticket(
    priv: Ed25519PrivateKey,
    key_id: str,
    *,
    subscription_id: str = "sub_wo64_001",
    tenant_id: str | None = TID,
    instance_id: str | None = None,
    ticket_type: str = "subscription",
    not_before: str = "2026-01-01T00:00:00+08:00",
    expires_at: str = "2028-12-31T23:59:59+08:00",
) -> str:
    payload = {
        "plan_label": "新经销快消专家智囊年度订阅会员",
        "subscription_id": subscription_id,
        "product_scope": "expert_membership_mcp",
        "not_before": not_before,
        "expires_at": expires_at,
        "tenant_id": tenant_id,
        "instance_id": instance_id,
        "ticket_type": ticket_type,
    }
    payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    signature = priv.sign(payload_bytes)
    p_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    s_b64 = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return f"zkm1.{key_id}.{p_b64}.{s_b64}"


def _activate(
    ticket: str,
    config_dir: Path,
    *,
    now_dt: datetime = NOW,
    cfg: CloudAdvisorConfigRow | None = None,
    mcp_base_url: str = "",
) -> M.ExpertMembershipView:
    return M.activate_or_renew_expert_membership(
        tenant_id=TID,
        actor_user_id="u_boss",
        subscription_code=ticket,
        mcp_base_url=mcp_base_url,
        consent_accepted=True,
        config_dir=config_dir,
        cfg=cfg,
        now_dt=now_dt,
    )


def _viewer(role: str = "boss") -> ViewerContext:
    return ViewerContext(
        tenant_id=TID,
        user_id=f"u_{role}",
        username=f"user_{role}",
        role=role,
        is_demo=False,
        auth_method="session",
    )


def _active_view(mcp_base_url: str) -> M.ExpertMembershipView:
    return M.ExpertMembershipView(
        status="active",
        enabled=True,
        mcp_mounted=True,
        plan_label="合成专家会员",
        subscription_id="sub_wo64_remote",
        code_masked="XJX-****0001",
        mcp_base_url=mcp_base_url,
        activated_at="2026-12-01T00:00:00+08:00",
        expires_at="2028-12-31T23:59:59+08:00",
        expires_date="2028-12-31",
        days_remaining=365,
        consent_accepted=True,
        zero_egress_locked=False,
        tools=list(M.EXPERT_MCP_CATALOG),
    )


def _remote_cloud_cfg(
    *,
    tenant_id: str = TID,
    cloud_base_url: str = REMOTE_BASE,
    instance_id: str = "inst_wo64",
) -> CloudAdvisorConfigRow:
    return CloudAdvisorConfigRow(
        tenant_id=tenant_id,
        cloud_enabled=True,
        cloud_base_url=cloud_base_url,
        instance_id=instance_id,
        principal_id="p_wo64",
        allowed_roles=("boss", "finance", "ops", "scm", "admin"),
        byok_enabled=True,
    )


_REMOTE_ARGS: dict[str, Any] = {
    "issue_scenario": "high_return_rate",
    "category_type": "beverage",
    "channel_type": "traditional_gt",
    "return_rate_pct": 8.0,
    "gross_margin_pct": 0.0,
    "top1_return_share_pct": 42.0,
    "ar_to_monthly_sales_ratio": 6.05,
    "derived_from": {
        "return_rate_pct": {
            "tool": "get_company_overview",
            "json_path": "$.data.kpi.return_rate_pct",
        }
    },
}


def _remote_content() -> dict[str, Any]:
    return {
        "knowledge_version": "kb-remote-wo64",
        "input_ratios": {"return_rate_pct": 8.0, "top1_return_share_pct": 42.0},
        "reference_thresholds": {"healthy_return_rate_max_pct": 6.0},
        "expert_findings": ["行业参考发现"],
        "action_playbooks": ["复核头部退货"],
    }


def _rpc(content: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": "expert_mcp_1",
        "result": {
            "isError": False,
            "structuredContent": _remote_content() if content is None else content,
        },
    }


def _assert_signed_request(
    request: httpx.Request, *, pub_b64: str, instance_id: str = "inst_wo64"
) -> None:
    assert request.headers.get("X-SMB-Instance-Id") == instance_id
    assert request.headers.get("X-SMB-Timestamp")
    assert request.headers.get("X-SMB-Nonce")
    signature = request.headers.get("X-SMB-Signature")
    assert signature
    assert "X-Zhuoke-Subscription-Id" not in request.headers
    assert all(k.lower() != "x-zhuoke-subscription-id" for k in request.headers)
    timestamp = request.headers["X-SMB-Timestamp"]
    nonce = request.headers["X-SMB-Nonce"]
    body_sha = hashlib.sha256(request.content).hexdigest()
    message = f"{timestamp}\nPOST\n/api/zhuoke/v1/mcp/tools/call\n{body_sha}\n{nonce}".encode()
    pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(pub_b64))
    pub.verify(base64.b64decode(signature), message)


# --------------------------------------------------------------------------- #
# 任务 1：信任根按用途物理隔离
# --------------------------------------------------------------------------- #


def test_env_extra_pubkey_cannot_forge_zkm1_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv = Ed25519PrivateKey.generate()
    pub_b64 = _pub_b64(priv)
    monkeypatch.setenv("SMB_EXTRA_TRUSTED_PUBKEY", f"wo64-evil:{pub_b64}")
    ticket = _make_ticket(priv, "wo64-evil")
    with pytest.raises(CloudAdvisorError) as exc:
        _activate(ticket, tmp_path)
    assert exc.value.code == "invalid_subscription_sig"
    assert exc.value.status_code == 400

    # 就算环境变量冒充官方会员公钥 ID，也绝不能覆写官方信任根
    monkeypatch.setenv(
        "SMB_EXTRA_TRUSTED_PUBKEY", f"{OFFICIAL_MEMBERSHIP_KEY_ID}:{pub_b64}"
    )
    spoofed = _make_ticket(priv, OFFICIAL_MEMBERSHIP_KEY_ID)
    with pytest.raises(CloudAdvisorError) as exc2:
        _activate(spoofed, tmp_path)
    assert exc2.value.code == "invalid_subscription_sig"


@pytest.mark.parametrize(
    "key_id", [OFFICIAL_DEFAULT_KEY_ID, "xjx-ext-bundle-2026"]
)
def test_other_official_keys_cannot_sign_membership_ticket(
    key_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv = Ed25519PrivateKey.generate()
    monkeypatch.setitem(updater_trust.OFFICIAL_TRUSTED_PUBKEYS, key_id, _pub_b64(priv))
    ticket = _make_ticket(priv, key_id)
    with pytest.raises(CloudAdvisorError) as exc:
        _activate(ticket, tmp_path)
    assert exc.value.code == "invalid_subscription_sig"


def test_membership_key_cannot_verify_board_pack_or_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv_b64, pub_b64 = generate_ed25519_keypair()
    monkeypatch.setitem(
        updater_trust.OFFICIAL_TRUSTED_PUBKEYS, OFFICIAL_MEMBERSHIP_KEY_ID, pub_b64
    )
    payload = b'{"demo":"board_pack"}'
    sig = sign_ed25519(payload, priv_b64)

    assert (
        verify_ed25519_signature(
            payload,
            sig,
            key_id=OFFICIAL_MEMBERSHIP_KEY_ID,
            purpose="membership_ticket",
            allow_extra_env=False,
        )
        == OFFICIAL_MEMBERSHIP_KEY_ID
    )
    for purpose in (None, "board_pack", "channel_manifest", "cognition_bundle"):
        with pytest.raises(SignatureVerificationError):
            verify_ed25519_signature(
                payload, sig, key_id=OFFICIAL_MEMBERSHIP_KEY_ID, purpose=purpose
            )

    keys_default = resolve_trusted_pubkeys()
    assert OFFICIAL_MEMBERSHIP_KEY_ID not in keys_default
    assert OFFICIAL_DEFAULT_KEY_ID in keys_default
    assert OFFICIAL_MEMBERSHIP_KEY_ID not in resolve_trusted_pubkeys(purpose="board_pack")
    assert set(resolve_trusted_pubkeys(purpose="membership_ticket")) == {
        OFFICIAL_MEMBERSHIP_KEY_ID
    }


# --------------------------------------------------------------------------- #
# 任务 2：抗系统时钟回拨
# --------------------------------------------------------------------------- #


def test_clock_rollback_blocks_view_and_activation_while_tolerance_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv, _pub = _install_membership_key(monkeypatch)
    ticket = _make_ticket(priv, OFFICIAL_MEMBERSHIP_KEY_ID)
    view = _activate(ticket, tmp_path)
    assert view.status == "active"
    assert view.mcp_mounted is True

    hwm_path = M._clock_hwm_path(TID, tmp_path)
    assert hwm_path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(os.lstat(hwm_path).st_mode) == 0o600

    # 5 分钟容差内（恰好 300s）仍正常有效
    within = M.resolve_expert_membership_view(
        tenant_id=TID,
        config_dir=tmp_path,
        now_dt=NOW - timedelta(seconds=300),
    )
    assert within.status == "active"
    assert within.mcp_mounted is True

    # 回拨超过 300s：离线票据立刻失效（Fail-Closed），且开关切换同步拒绝
    rolled = M.resolve_expert_membership_view(
        tenant_id=TID,
        config_dir=tmp_path,
        now_dt=NOW - timedelta(seconds=301),
    )
    assert rolled.status == "invalid"
    assert rolled.enabled is False
    assert rolled.mcp_mounted is False
    assert rolled.status_reason == "clock_rollback"

    with pytest.raises(CloudAdvisorError) as exc_toggle:
        M.set_expert_membership_enabled(
            tenant_id=TID,
            actor_user_id="u_boss",
            enabled=False,
            config_dir=tmp_path,
            now_dt=NOW - timedelta(seconds=301),
        )
    assert exc_toggle.value.code == "clock_rollback"

    with pytest.raises(CloudAdvisorError) as exc:
        _activate(ticket, tmp_path, now_dt=NOW - timedelta(seconds=400))
    assert exc.value.code == "clock_rollback"
    assert exc.value.status_code == 400


def test_deleted_corrupt_perms_or_symlink_clock_hwm_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv, _pub = _install_membership_key(monkeypatch)
    ticket = _make_ticket(priv, OFFICIAL_MEMBERSHIP_KEY_ID, subscription_id="sub_wo64_corrupt")
    _activate(ticket, tmp_path)
    hwm_path = M._clock_hwm_path(TID, tmp_path)
    assert hwm_path.is_file()

    # 1) P1-1a 关键防绕过：删除高水位文件后（即使顺带回拨系统时钟），绝不能 Fail-Open 重置！
    hwm_path.unlink()
    deleted_view = M.resolve_expert_membership_view(
        tenant_id=TID, config_dir=tmp_path, now_dt=NOW - timedelta(days=30)
    )
    assert deleted_view.status == "invalid"
    assert deleted_view.status_reason == "clock_state_unavailable"
    assert deleted_view.mcp_mounted is False
    assert not hwm_path.exists()
    with pytest.raises(CloudAdvisorError) as exc_del_toggle:
        M.set_expert_membership_enabled(
            tenant_id=TID,
            actor_user_id="u_boss",
            enabled=True,
            config_dir=tmp_path,
            now_dt=NOW,
        )
    assert exc_del_toggle.value.code == "clock_state_unavailable"
    with pytest.raises(CloudAdvisorError) as exc_del_act:
        _activate(
            _make_ticket(priv, OFFICIAL_MEMBERSHIP_KEY_ID, subscription_id="sub_wo64_del2"),
            tmp_path,
            now_dt=NOW - timedelta(days=30),
        )
    assert exc_del_act.value.code == "clock_state_unavailable"

    # 2) 文件损坏 -> clock_state_unavailable
    hwm_path.write_text("{not-json", encoding="utf-8")
    if os.name != "nt":
        os.chmod(hwm_path, 0o600)
    corrupt_view = M.resolve_expert_membership_view(
        tenant_id=TID, config_dir=tmp_path, now_dt=NOW
    )
    assert corrupt_view.status == "invalid"
    assert corrupt_view.status_reason == "clock_state_unavailable"
    assert corrupt_view.mcp_mounted is False
    new_ticket = _make_ticket(
        priv, OFFICIAL_MEMBERSHIP_KEY_ID, subscription_id="sub_wo64_corrupt2"
    )
    with pytest.raises(CloudAdvisorError) as exc:
        _activate(new_ticket, tmp_path)
    assert exc.value.code == "clock_state_unavailable"

    if os.name != "nt":
        # 3) 宽松权限 0o644 -> clock_state_unavailable
        hwm_path.write_text(
            json.dumps({"version": 1, "tenant_id": TID, "high_water_utc": NOW.isoformat()}),
            encoding="utf-8",
        )
        os.chmod(hwm_path, 0o644)
        perms_view = M.resolve_expert_membership_view(
            tenant_id=TID, config_dir=tmp_path, now_dt=NOW
        )
        assert perms_view.status == "invalid"
        assert perms_view.status_reason == "clock_state_unavailable"

        # 4) 符号链接 -> clock_state_unavailable
        hwm_path.unlink()
        target = tmp_path / "dummy-clock-target.json"
        target.write_text(
            json.dumps({"version": 1, "tenant_id": TID, "high_water_utc": NOW.isoformat()}),
            encoding="utf-8",
        )
        hwm_path.symlink_to(target)
        symlink_view = M.resolve_expert_membership_view(
            tenant_id=TID, config_dir=tmp_path, now_dt=NOW
        )
        assert symlink_view.status == "invalid"
        assert symlink_view.status_reason == "clock_state_unavailable"


def test_clock_hwm_is_per_tenant_and_rejects_cross_tenant_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv, _pub = _install_membership_key(monkeypatch)
    tid_b = "tenant_wo64_other"
    t_a = _make_ticket(priv, OFFICIAL_MEMBERSHIP_KEY_ID, subscription_id="sub_ta", tenant_id=TID)
    t_b = _make_ticket(priv, OFFICIAL_MEMBERSHIP_KEY_ID, subscription_id="sub_tb", tenant_id=tid_b)
    assert _activate(t_a, tmp_path).status == "active"
    assert (
        M.activate_or_renew_expert_membership(
            tenant_id=tid_b,
            actor_user_id="u_boss",
            subscription_code=t_b,
            mcp_base_url="",
            consent_accepted=True,
            config_dir=tmp_path,
            now_dt=NOW,
        ).status
        == "active"
    )
    path_a = M._clock_hwm_path(TID, tmp_path)
    path_b = M._clock_hwm_path(tid_b, tmp_path)
    assert path_a != path_b

    # 删除租户 A 的高水位仅冻结租户 A，不影响租户 B；将 B 的文件冒充 A 也会被 tenant_id 校验拦截
    path_a.unlink()
    assert (
        M.resolve_expert_membership_view(
            tenant_id=tid_b, config_dir=tmp_path, now_dt=NOW
        ).status
        == "active"
    )
    path_a.write_text(path_b.read_text(encoding="utf-8"), encoding="utf-8")
    if os.name != "nt":
        os.chmod(path_a, 0o600)
    swapped = M.resolve_expert_membership_view(
        tenant_id=TID, config_dir=tmp_path, now_dt=NOW
    )
    assert swapped.status == "invalid"
    assert swapped.status_reason == "clock_state_unavailable"


# --------------------------------------------------------------------------- #
# 任务 3：远端专家 MCP 白名单、签名鉴权、递归 PII 与信任标注
# --------------------------------------------------------------------------- #


def test_untrusted_remote_host_fails_closed_with_zero_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_rpc())

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    cloud_cfg = _remote_cloud_cfg(cloud_base_url="https://trusted.example.com")
    result = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_active_view("https://evil.example.com"),
        tool_name="expert_mcp_channel_diagnosis",
        raw_args=_REMOTE_ARGS,
        cloud_cfg=cloud_cfg,
        config_dir=tmp_path,
        http_client=client,
    )
    assert requests == []
    assert result["source"] == "local_expert_operator"
    assert result["fallback_reason"] == "untrusted_remote_host"
    assert result["advisory_trust_level"] == "deterministic_local"

    # 没有受信任白名单（无 cfg 且无 promo）同样绝不发起网络请求
    empty_result = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_active_view(REMOTE_BASE),
        tool_name="expert_mcp_channel_diagnosis",
        raw_args=_REMOTE_ARGS,
        config_dir=tmp_path,
        http_client=client,
    )
    assert requests == []
    assert empty_result["fallback_reason"] == "untrusted_remote_host"


@pytest.mark.parametrize("instance_id", ["", "inst_wo64"])
def test_remote_auth_unconfigured_fails_closed_with_zero_http(
    instance_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 未创建本地 Ed25519 私钥文件（即使 instance_id 非空也视为未配置）
    key_path = CA._ed25519_key_path(TID, tmp_path)
    assert not key_path.exists()
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_rpc())

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    cloud_cfg = _remote_cloud_cfg(instance_id=instance_id)
    result = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_active_view(REMOTE_BASE),
        tool_name="expert_mcp_channel_diagnosis",
        raw_args=_REMOTE_ARGS,
        cloud_cfg=cloud_cfg,
        config_dir=tmp_path,
        http_client=client,
    )
    assert requests == []
    assert result["source"] == "local_expert_operator"
    assert result["fallback_reason"] == "remote_auth_unconfigured"
    assert result["advisory_trust_level"] == "deterministic_local"
    assert not key_path.exists()


def test_remote_call_signs_ed25519_request_and_marks_untrusted_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _priv, pub_b64, _fp = CA.ensure_local_ed25519_keypair(
        CA._ed25519_key_path(TID, tmp_path)
    )
    key_path = CA._ed25519_key_path(TID, tmp_path)
    assert key_path.is_file()
    assert CA.ensure_local_ed25519_keypair(key_path)[1] == pub_b64
    seen_requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        _assert_signed_request(request, pub_b64=pub_b64, instance_id="inst_wo64")
        seen_requests.append(request)
        return httpx.Response(200, json=_rpc())

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    captured_pin_kwargs: dict[str, Any] = {}
    real_make_pinned = CA._make_pinned_client

    def _spy_make_pinned(base: str, **kwargs: Any) -> tuple[httpx.Client, str, bool, bool]:
        captured_pin_kwargs.update(kwargs)
        return real_make_pinned(base, **kwargs)

    monkeypatch.setattr(M, "_make_pinned_client", _spy_make_pinned)

    result = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_active_view(REMOTE_BASE),
        tool_name="expert_mcp_channel_diagnosis",
        raw_args=_REMOTE_ARGS,
        cloud_cfg=_remote_cloud_cfg(),
        config_dir=tmp_path,
        http_client=client,
    )
    assert len(seen_requests) == 1
    assert captured_pin_kwargs["allowed_hosts"] == ("expert-mcp.example.com",)
    assert result["source"] == "remote_expert_mcp"
    assert result["fallback_reason"] == "none"
    assert result["advisory_trust_level"] == "untrusted_remote_advisory"


@pytest.mark.parametrize(
    "leak",
    ["13812345678", "leak@example.com", "XSFH2612140148", "110101199001011234"],
)
def test_sanitize_blocks_deep_nested_pii(leak: str) -> None:
    raw_args = {
        "issue_scenario": "general_health_check",
        "derived_from": {
            "return_rate_pct": {
                "tool": "get_company_overview",
                "json_path": "$.data.kpi.return_rate_pct",
                "meta": {"nested": [{"note": leak}]},
            }
        },
    }
    with pytest.raises(ValueError, match="拦截"):
        M.sanitize_expert_mcp_arguments("expert_mcp_channel_diagnosis", raw_args)


def test_sanitize_blocks_excessive_nesting_and_filters_derived_from() -> None:
    deep: dict[str, Any] = {"leaf": "x"}
    for _ in range(12):
        deep = {"nested": deep}
    with pytest.raises(ValueError, match="拦截"):
        M.sanitize_expert_mcp_arguments(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "general_health_check", "extra": deep},
        )

    cleaned = M.sanitize_expert_mcp_arguments(
        "expert_mcp_channel_diagnosis",
        {
            "issue_scenario": "high_return_rate",
            "return_rate_pct": 8.0,
            "derived_from": {
                "return_rate_pct": {
                    "tool": "get_company_overview",
                    "json_path": "$.data.kpi.return_rate_pct",
                    "value": 8.0,
                    "window": "2026-12",
                    "formula": "returns/net_sales",
                    "customer_name": "兴隆批发商行",
                    "nested": {"private": "应被过滤文本"},
                    "denominator": {
                        "tool": "get_company_overview",
                        "json_path": "$.data.kpi.net_sales_cents",
                        "customer_name": "应被过滤",
                    },
                },
                "not_a_metric": {"tool": "x", "json_path": "$.x"},
            },
        },
    )
    assert set(cleaned["derived_from"]) == {"return_rate_pct"}
    ref = cleaned["derived_from"]["return_rate_pct"]
    assert ref["tool"] == "get_company_overview"
    assert ref["json_path"] == "$.data.kpi.return_rate_pct"
    assert ref["value"] == 8.0
    assert ref["window"] == "2026-12"
    assert ref["formula"] == "returns/net_sales"
    assert ref["denominator"] == {
        "tool": "get_company_overview",
        "json_path": "$.data.kpi.net_sales_cents",
    }
    assert "customer_name" not in ref
    assert "nested" not in ref
    assert "兴隆批发商行" not in json.dumps(cleaned, ensure_ascii=False)


@pytest.mark.parametrize(
    "variant_leak",
    [
        "１３８１２３４５６７８",
        "138-1234-5678",
        "138\u200b12345678",
        "xsfh-20260001",
        "leak＠example.com",
        13812345678,
        13812345678.0,
        float("nan"),
        float("inf"),
    ],
)
def test_sanitize_blocks_nfkc_separator_int_and_nonfinite_variants(variant_leak: Any) -> None:
    raw_args = {
        "issue_scenario": "general_health_check",
        "derived_from": {
            "return_rate_pct": {
                "tool": "get_company_overview",
                "json_path": "$.data.kpi.return_rate_pct",
                "value": variant_leak,
            }
        },
    }
    with pytest.raises(ValueError, match="拦截"):
        M.sanitize_expert_mcp_arguments("expert_mcp_channel_diagnosis", raw_args)


def test_sanitize_filters_free_text_in_insufficient_fields() -> None:
    cleaned = M.sanitize_expert_mcp_arguments(
        "expert_mcp_channel_diagnosis",
        {
            "issue_scenario": "general_health_check",
            "insufficient_fields": ["return_rate_pct", "张三商贸有限公司", "gross_margin_pct"],
            "derived_from": {
                "return_rate_pct": {
                    "tool": "get_company_overview",
                    "formula": "growth-rate",
                    "window": "north-east",
                }
            },
        },
    )
    assert cleaned["insufficient_fields"] == ["return_rate_pct", "gross_margin_pct"]
    assert cleaned["derived_from"]["return_rate_pct"]["formula"] == "growth-rate"


def test_inactive_tenant_status_check_has_zero_hwm_side_effect(tmp_path: Path) -> None:
    view = M.resolve_expert_membership_view(
        tenant_id="tenant_never_active", config_dir=tmp_path, now_dt=NOW
    )
    assert view.status == "inactive"
    assert not (tmp_path / "byok" / "expert_membership_redemptions").exists()


def test_cloud_disabled_and_channel_manifest_env_pubkey_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) 用户关闭 cloud_enabled 后，即使私钥与白名单完备也绝不外发远端专家 MCP
    CA.ensure_local_ed25519_keypair(CA._ed25519_key_path(TID, tmp_path))
    seen: list[httpx.Request] = []
    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: (seen.append(req), httpx.Response(200))[1])
    )
    disabled_cfg = CloudAdvisorConfigRow(
        tenant_id=TID,
        cloud_enabled=False,
        cloud_base_url=REMOTE_BASE,
        instance_id="inst_wo64",
    )
    res = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_active_view(REMOTE_BASE),
        tool_name="expert_mcp_channel_diagnosis",
        raw_args=_REMOTE_ARGS,
        cloud_cfg=disabled_cfg,
        config_dir=tmp_path,
        http_client=client,
    )
    assert seen == []
    assert res["source"] == "local_expert_operator"
    assert res["fallback_reason"] == "cloud_disabled"

    # 2) SMB_EXTRA_TRUSTED_PUBKEY 绝不能自签 advisor-channel-manifest.json
    evil_priv, evil_pub = generate_ed25519_keypair()
    monkeypatch.setenv("SMB_EXTRA_TRUSTED_PUBKEY", f"evil-manifest-key:{evil_pub}")
    payload = {
        "schema_version": "1",
        "key_id": "evil-manifest-key",
        "published_at": "2026-12-01T00:00:00Z",
        "expires_at": "2027-12-31T00:00:00Z",
        "cloud_base_url": "https://evil.example.com",
        "wechat_display_name": "伪造渠道",
        "wechat_qr_text": "https://evil.example.com/qr",
    }
    sig = sign_ed25519(updater_trust.canonical_json_bytes(payload), evil_priv)
    with pytest.raises(SignatureVerificationError):
        CA.parse_and_verify_channel_manifest(payload, sig)
