"""字段出网掩码测试（WO-03 放行门禁）。

覆盖：LLM 出口剥成本、群聊只出白名单聚合指标、私信剥手机号、
策略文件缺失时 fail-closed 最严处理。
"""

from __future__ import annotations

import pytest

from shangmao.security.egress import DataEgressGuard, EgressContext, EgressPolicy
from shangmao.security.signed_link import sign_detail_link, verify_detail_link

pytestmark = pytest.mark.contract


@pytest.fixture
def guard() -> DataEgressGuard:
    policy = EgressPolicy.from_dict(
        {
            "deny_fields": {
                "llm": ["unit_cost_cents", "bank_account"],
                "wecom_private": ["phone", "bank_account"],
                "wecom_group": ["phone", "bank_account", "unit_cost_cents"],
            },
            "group_allow_metrics": ["net_sales_cents", "order_count", "period"],
        }
    )
    return DataEgressGuard(policy)


class TestLlmEgress:
    def test_cost_fields_stripped_before_llm(self, guard):
        payload = {"sku": "P1", "unit_cost_cents": 500, "trade_unit_price_cents": 1000}
        result = guard.filter(payload, EgressContext.LLM)
        assert "unit_cost_cents" not in result.payload
        assert result.payload["trade_unit_price_cents"] == 1000
        assert result.stripped_fields == ["unit_cost_cents"]

    def test_phone_masked_in_text(self, guard):
        payload = {"note": "店主电话 13812345678，下午再谈"}
        result = guard.filter(payload, EgressContext.LLM)
        assert "13812345678" not in result.payload["note"]
        assert "138****" in result.payload["note"]


class TestGroupEgress:
    def test_group_digest_only_allowlisted_metrics(self, guard):
        payload = {
            "net_sales_cents": 123456,
            "order_count": 42,
            "period": "2026-11-24",
            "unit_cost_cents": 500,
            "customer_phone": "13812345678",
        }
        digest = guard.group_digest(payload)
        assert digest == {
            "net_sales_cents": 123456,
            "order_count": 42,
            "period": "2026-11-24",
        }


class TestFailClosed:
    def test_missing_policy_file_is_strictest(self, tmp_path):
        strict = DataEgressGuard(EgressPolicy.load(tmp_path / "nonexistent.yaml"))
        payload = {"unit_cost_cents": 1, "phone": "13812345678", "sku": "P1"}
        for ctx in EgressContext:
            result = strict.filter(payload, ctx)
            assert "unit_cost_cents" not in result.payload
            assert "phone" not in result.payload
            assert result.payload["sku"] == "P1"


class TestSignedLink:
    def test_sign_and_verify_roundtrip(self, monkeypatch):
        monkeypatch.setenv("SMB_LINK_SECRET", "test-secret-32bytes-long-enough!!")
        link = sign_detail_link("https://bot.local/d", "sales_order:S-217", ttl_seconds=60)
        assert "sig=" in link
        assert "exp=" in link
        # 从链接拆参数校验
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(link).query)
        assert verify_detail_link(qs["doc"][0], int(qs["exp"][0]), qs["sig"][0])

    def test_tampered_link_rejected(self, monkeypatch):
        monkeypatch.setenv("SMB_LINK_SECRET", "test-secret-32bytes-long-enough!!")
        link = sign_detail_link("https://bot.local/d", "sales_order:S-217", ttl_seconds=60)
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(link).query)
        assert not verify_detail_link("sales_order:S-999", int(qs["exp"][0]), qs["sig"][0])

    def test_expired_link_rejected(self, monkeypatch):
        monkeypatch.setenv("SMB_LINK_SECRET", "test-secret-32bytes-long-enough!!")
        link = sign_detail_link("https://bot.local/d", "sales_order:S-217", ttl_seconds=-1)
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(link).query)
        assert not verify_detail_link(qs["doc"][0], int(qs["exp"][0]), qs["sig"][0])

    def test_missing_secret_env_fails_closed(self, monkeypatch):
        monkeypatch.delenv("SMB_LINK_SECRET", raising=False)
        with pytest.raises(RuntimeError):
            sign_detail_link("https://bot.local/d", "x")
        assert not verify_detail_link("x", 0, "bad")
