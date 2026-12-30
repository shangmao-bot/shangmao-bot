"""V21-WO-04 单元测试：scrypt 口令策略、双维度防爆破、可信反代 IP 与 Host 防 DNS Rebinding。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from shangmao.api.app import create_app
from shangmao.auth.host_guard import is_host_allowed, normalize_hostname, parse_allowed_hosts
from shangmao.auth.passwords import (
    PasswordPolicyError,
    hash_password,
    validate_password_policy,
    verify_password,
)
from shangmao.auth.rate_limit import LoginRateLimiter, resolve_client_ip
from shangmao.auth.sessions import generate_token, hash_token

pytestmark = pytest.mark.unit


def test_password_policy_and_scrypt_hash_verify() -> None:
    assert validate_password_policy("short1a") != []
    assert validate_password_policy("onlyletterslong") != []
    assert validate_password_policy("123456789012") != []
    assert validate_password_policy("password123") != []
    assert validate_password_policy("alice12345", username="alice12345") != []
    assert validate_password_policy(" ValidPass123 ") != []
    assert validate_password_policy("A" * 129 + "1") != []

    assert validate_password_policy("ShangMao#2026", username="boss") == []

    with pytest.raises(PasswordPolicyError):
        hash_password("weak", username="boss")

    h1 = hash_password("ShangMao#2026", username="boss")
    h2 = hash_password("ShangMao#2026", username="boss")
    assert h1.startswith("scrypt$16384$8$1$")
    assert h1 != h2  # 每次随机盐
    assert verify_password("ShangMao#2026", h1) is True
    assert verify_password("ShangMao#2027", h1) is False
    assert verify_password("ShangMao#2026", "scrypt$bad$format") is False
    assert verify_password("", h1) is False


def test_token_generation_and_hashing() -> None:
    raw1, digest1 = generate_token(prefix="smb_pat_")
    raw2, digest2 = generate_token(prefix="smb_pat_")
    assert raw1.startswith("smb_pat_")
    assert raw1 != raw2
    assert len(digest1) == 64
    assert digest1 == hash_token(raw1)
    assert digest1 != digest2


def test_login_rate_limiter_dual_dimension_and_proxy_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SMB_LOGIN_MAX_FAILURES", "5")
    monkeypatch.setenv("SMB_LOGIN_MAX_IP_FAILURES", "5")
    monkeypatch.setenv("SMB_LOGIN_LOCKOUT_SECONDS", "900")
    rl = LoginRateLimiter()

    # 同一 IP 连续 5 次针对不同账号失败 -> 触发显式 IP 锁定
    for idx in range(5):
        dec = rl.check(client_ip="192.168.1.50", username=f"u{idx}", now=100.0, check_db=False)
        assert dec.allowed
        rl.record_failure(client_ip="192.168.1.50", username=f"u{idx}", now=100.0 + idx)

    dec_ip = rl.check(client_ip="192.168.1.50", username="fresh", now=120.0, check_db=False)
    assert not dec_ip.allowed
    assert dec_ip.retry_after_seconds > 0

    # 默认 IP 阈值与账号阈值解耦：单账号 5 次失败只锁该账号，不误伤同 NAT 同事
    monkeypatch.delenv("SMB_LOGIN_MAX_IP_FAILURES", raising=False)
    rl_nat = LoginRateLimiter()
    for idx in range(5):
        rl_nat.record_failure(client_ip="192.168.1.60", username="sales1", now=100.0 + idx)
    locked_sales = rl_nat.check(
        client_ip="192.168.1.60", username="sales1", now=110.0, check_db=False
    )
    assert not locked_sales.allowed
    ok_boss = rl_nat.check(client_ip="192.168.1.60", username="boss", now=110.0, check_db=False)
    assert ok_boss.allowed

    # 不同 IP 针对同一账号失败 5 次 -> 触发账号锁定
    for idx in range(5):
        rl.record_failure(client_ip=f"10.0.0.{idx + 1}", username="boss", now=200.0 + idx)
    dec_user = rl.check(client_ip="10.0.0.99", username="boss", now=210.0, check_db=False)
    assert not dec_user.allowed

    # 窗口过期后自动解锁
    assert rl.check(client_ip="10.0.0.99", username="boss", now=1200.0, check_db=False).allowed

    # 成功登录清除该账号失败计数
    rl.record_failure(client_ip="10.0.0.88", username="fin", now=1300.0)
    rl.record_success(username="fin")
    assert rl.check(client_ip="10.0.0.88", username="fin", now=1305.0, check_db=False).allowed

    # 可信反代真实 IP 解析：默认不信任伪造 X-Forwarded-For
    monkeypatch.delenv("SMB_TRUSTED_PROXY_CIDRS", raising=False)
    req_untrusted = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.9"),
        headers={"X-Forwarded-For": "1.2.3.4", "CF-Connecting-IP": "5.6.7.8"},
    )
    assert resolve_client_ip(req_untrusted) == "203.0.113.9"  # type: ignore[arg-type]

    # 配置可信反代网段后，按从右向左跳过可信代理链取真实客户端 IP
    monkeypatch.setenv("SMB_TRUSTED_PROXY_CIDRS", "127.0.0.1/32,10.0.0.0/8")
    req_proxy = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.7, 10.1.2.3"},
    )
    assert resolve_client_ip(req_proxy) == "198.51.100.7"  # type: ignore[arg-type]


def test_host_guard_blocks_dns_rebinding_and_malformed_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert normalize_hostname("192.168.1.20:8000") == "192.168.1.20"
    assert normalize_hostname("[::1]:8000") == "::1"
    assert normalize_hostname("evil.com@good.com") is None
    assert normalize_hostname("bad host") is None

    allowed = parse_allowed_hosts(["192.168.1.20", "*.bot.example.com"])
    assert is_host_allowed("192.168.1.20:8000", allowed_hosts=allowed)
    assert is_host_allowed("shop.bot.example.com", allowed_hosts=allowed)
    assert not is_host_allowed("evil.attacker.invalid", allowed_hosts=allowed)

    app = create_app(allowed_hosts=["192.168.1.20", "bot.local"])
    with TestClient(app) as client:
        assert client.get("/healthz", headers={"Host": "127.0.0.1:8000"}).status_code == 200
        assert client.get("/healthz", headers={"Host": "192.168.1.20:8000"}).status_code == 200
        assert client.get("/healthz", headers={"Host": "bot.local"}).status_code == 200
        bad = client.get("/healthz", headers={"Host": "rebind.evil.invalid"})
        assert bad.status_code == 400
        assert "DNS Rebinding" in bad.json()["detail"]

    # 畸形 Host 在无白名单模式也拦截
    monkeypatch.delenv("SMB_ALLOWED_HOSTS", raising=False)
    with TestClient(create_app()) as client:
        assert client.get("/healthz", headers={"Host": "bad@host"}).status_code == 400
