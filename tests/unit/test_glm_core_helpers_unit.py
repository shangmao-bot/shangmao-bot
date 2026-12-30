"""w2-core-helpers-unit：5 个薄测核心纯逻辑模块的离线单元测试。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from shangmao.api.security_headers import (
    DEFAULT_CSP,
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    SecurityHeadersAndBodyLimitMiddleware,
    resolve_max_body_bytes,
)
from shangmao.diagnosis.case_retrieval import (
    MechanismCaseRecord,
    _score_mechanism_match,
    _stage_state_compatible,
    load_mechanism_cases,
    retrieve_cases_by_keyword_baseline,
    retrieve_cases_by_mechanism,
)
from shangmao.diagnosis.models import MechanismSignature
from shangmao.diagnosis.skill_spec import (
    DiagnosisSpecError,
    list_registered_skills,
    load_skill_spec,
    load_strict_yaml,
)
from shangmao.ingest.date_utils import (
    has_time_component,
    normalize_date_str,
    normalize_optional_date_str,
    normalize_posted_at_str,
)
from shangmao.ingest.redaction import (
    filter_whitelisted,
    is_pii_key,
    merge_whitelisted,
    redact_pii_text,
    redact_structured_key,
    sanitize_payload,
)

pytestmark = pytest.mark.unit


class TestDateUtils:
    def test_compact_ymd_and_excel_serial(self) -> None:
        assert normalize_date_str(20240229) == "2024-02-29"
        assert normalize_date_str(45351) == "2024-02-29"
        assert normalize_date_str("45351.0") == "2024-02-29"

    def test_non_padded_and_chinese_separators(self) -> None:
        assert normalize_date_str("2024/2/9") == "2024-02-09"
        assert normalize_date_str("2024.2.9") == "2024-02-09"
        assert normalize_date_str("2024年2月9日") == "2024-02-09"

    def test_utc_z_crosses_midnight_into_shanghai(self) -> None:
        assert normalize_date_str("2024-02-09T17:30:00Z") == "2024-02-10"
        assert normalize_date_str("2024-02-09T15:59:59Z") == "2024-02-09"
        assert normalize_date_str("2024-02-10T00:30:00+08:00") == "2024-02-10"

    def test_datetime_tz_and_naive_objects(self) -> None:
        aware = datetime(2024, 2, 9, 23, 30, tzinfo=UTC)
        assert normalize_date_str(aware) == "2024-02-10"
        assert normalize_date_str(datetime(2024, 2, 9, 23, 30)) == "2024-02-09"
        assert normalize_date_str(date(2024, 2, 9)) == "2024-02-09"

    def test_dmy_ambiguity_rejected(self) -> None:
        with pytest.raises(ValueError, match="歧义"):
            normalize_date_str("09/02/2024")
        with pytest.raises(ValueError, match="歧义"):
            normalize_date_str("9.2.2024")

    def test_invalid_calendar_and_time_rejected(self) -> None:
        with pytest.raises(ValueError, match="day is out of range"):
            normalize_date_str("2024-02-30")
        with pytest.raises(ValueError, match="时刻超界"):
            normalize_date_str("2024-02-09T24:00:00")
        with pytest.raises(ValueError, match="非法时区偏移"):
            normalize_date_str("2024-02-09T10:00:00+25:00")

    def test_empty_none_bool_and_bad_serial_rejected(self) -> None:
        with pytest.raises(ValueError, match="缺少有效日期"):
            normalize_date_str(None)
        with pytest.raises(ValueError, match="缺少有效日期"):
            normalize_date_str(True)
        with pytest.raises(ValueError, match="不能为空日期"):
            normalize_date_str("   ")
        with pytest.raises(ValueError, match="非法 Excel 日期序列号"):
            normalize_date_str(100)
        with pytest.raises(ValueError, match="NaN/Inf"):
            normalize_date_str(float("nan"))

    def test_optional_date(self) -> None:
        assert normalize_optional_date_str(None) is None
        assert normalize_optional_date_str("  ") is None
        assert normalize_optional_date_str("2024/2/9") == "2024-02-09"
        with pytest.raises(ValueError, match="无法识别的日期格式"):
            normalize_optional_date_str("not-a-date")

    def test_has_time_component(self) -> None:
        assert has_time_component(datetime(2024, 2, 9)) is True
        assert has_time_component("2024-02-09 10:00") is True
        assert has_time_component("2024-02-09") is False
        assert has_time_component(20240209) is False
        assert has_time_component(None) is False

    def test_posted_at_defaults_and_conversion(self) -> None:
        assert normalize_posted_at_str("", "2024/2/9") == "2024-02-09T18:00:00+08:00"
        assert normalize_posted_at_str("2024-02-09", "2024-02-09") == "2024-02-09T18:00:00+08:00"
        assert normalize_posted_at_str(20240209, "2024-02-09") == "2024-02-09T18:00:00+08:00"
        assert (
            normalize_posted_at_str("2024-02-09T17:30:00Z", "2024-02-09")
            == "2024-02-10T01:30:00+08:00"
        )
        assert (
            normalize_posted_at_str(datetime(2024, 2, 9, 8, 0, tzinfo=UTC), "2024-02-09")
            == "2024-02-09T16:00:00+08:00"
        )
        with pytest.raises(ValueError, match="歧义"):
            normalize_posted_at_str("09/02/2024", "2024-02-09")


_PHONE = "13812345678"
_ID_CARD = "11010119900307123X"
_BANK_CARD = "6222021234567890123"


class TestRedaction:
    def test_cn_and_traditional_pii_keys_detected(self) -> None:
        assert is_pii_key("客户手机号") is True
        assert is_pii_key("收貨人電話") is True
        assert is_pii_key("備註") is True
        assert is_pii_key("身份证号码") is True

    def test_en_pii_keys_detected_with_word_boundary(self) -> None:
        assert is_pii_key("customerPhoneNumber") is True
        assert is_pii_key("staff_tel_1") is True
        assert is_pii_key("customer_bank_account") is True
        assert is_pii_key("Ｅｍａｉｌ") is True

    def test_safe_business_keys_not_flagged(self) -> None:
        assert is_pii_key("warehouse_area") is False
        assert is_pii_key("hotel") is False
        assert is_pii_key("qqty") is False
        assert is_pii_key("memory") is False
        assert is_pii_key("mail_no") is False
        assert is_pii_key("") is False
        assert is_pii_key(None) is False

    def test_safe_exceptions_allow_override(self) -> None:
        assert is_pii_key("customer_phone", safe_exceptions=frozenset({"customer_phone"})) is False
        assert is_pii_key("customer_phone") is True

    def test_redact_pii_text_masks_high_confidence_values(self) -> None:
        text = f"电话{_PHONE}，证号{_ID_CARD}，卡号{_BANK_CARD}，邮箱 a.b@x.com"
        out = redact_pii_text(text)
        assert _PHONE not in out
        assert _ID_CARD not in out
        assert _BANK_CARD not in out
        assert "a.b@x.com" not in out
        assert "[PHONE_REDACTED]" in out
        assert "[ID_REDACTED]" in out
        assert "[BANK_REDACTED]" in out
        assert "[EMAIL_REDACTED]" in out

    def test_redact_pii_text_keeps_business_codes_and_amounts(self) -> None:
        assert redact_pii_text("单号 SO2024020900123 金额 1299.00 数量 138") == (
            "单号 SO2024020900123 金额 1299.00 数量 138"
        )
        assert redact_pii_text("") == ""
        assert redact_pii_text("138") == "138"

    def test_filter_whitelisted_drops_pii_and_non_whitelisted_and_redacts(self) -> None:
        row = {
            "order_id": "SO-0001",
            "ext_desc": f"手机 {_PHONE}",
            "customer_phone": _PHONE,
            "extra": "x",
            "blank": "",
        }
        out = filter_whitelisted(row, ["order_id", "ext_desc", "customer_phone", "blank"])
        assert out == {"order_id": "SO-0001", "ext_desc": "手机 [PHONE_REDACTED]"}

    def test_filter_whitelisted_keeps_empty_when_not_skipping(self) -> None:
        out = filter_whitelisted({"blank": "", "n2": None}, ["blank", "n2"], skip_empty=False)
        assert out == {"blank": "", "n2": None}

    def test_merge_whitelisted_does_not_overwrite_and_stringifies(self) -> None:
        target: dict[str, Any] = {"order_id": "SO-0001", "amount": 5}
        merge_whitelisted(target, {"order_id": "X", "ext": 12.5}, ["order_id", "ext"])
        assert target == {"order_id": "SO-0001", "amount": 5, "ext": "12.5"}

    def test_sanitize_payload_recursive(self) -> None:
        payload = {
            "ext_desc": f"电邮 {_PHONE}",
            "email": "a@b.com",
            "items": [{"phone": "1", "sku": "A-1"}, (_PHONE, 3)],
            "n": 1,
        }
        out = sanitize_payload(payload)
        assert "email" not in out
        assert out["items"][0] == {"sku": "A-1"}
        assert out["items"][1] == ("[PHONE_REDACTED]", 3)
        assert out["n"] == 1
        assert out["ext_desc"] == "电邮 [PHONE_REDACTED]"

    def test_redact_structured_key_is_deterministic_hmac_and_keeps_uniqueness(self) -> None:
        a1 = redact_structured_key(f"SO-{_PHONE}", salt="unit-salt")
        a2 = redact_structured_key(f"SO-{_PHONE}", salt="unit-salt")
        b1 = redact_structured_key("SO-13900000000", salt="unit-salt")
        assert a1 == a2
        assert a1 != b1
        assert _PHONE not in a1
        assert a1.startswith("SO-[PHONE_HMAC_")
        assert redact_structured_key("A-1", salt="s") == "A-1"


def _h(headers: list[tuple[bytes, bytes]]) -> dict[str, str]:
    return {k.decode(): v.decode() for k, v in headers}


async def _run_mw(
    mw: SecurityHeadersAndBodyLimitMiddleware,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    scheme: str = "http",
    body: bytes = b"",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []
    scope: dict[str, Any] = {
        "type": "http",
        "scheme": scheme,
        "headers": headers or [],
    }
    fed = False

    async def receive() -> dict[str, Any]:
        nonlocal fed
        if fed:
            return {"type": "http.disconnect"}
        fed = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await mw(scope, receive, send)
    return scope, sent


def _echo_app() -> Any:
    async def app(
        scope: dict[str, Any],
        receive: Any,
        send: Any,
    ) -> None:
        chunks = b""
        while True:
            msg = await receive()
            if msg["type"] != "http.request":
                break
            chunks += msg.get("body") or b""
            if not msg.get("more_body"):
                break
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": chunks, "more_body": False})

    return app


class TestSecurityHeaders:
    def test_default_csp_has_no_unsafe_script_and_is_offline(self) -> None:
        assert "script-src 'self'" in DEFAULT_CSP
        assert "unsafe-eval" not in DEFAULT_CSP
        assert "default-src 'self'" in DEFAULT_CSP
        assert "frame-ancestors 'none'" in DEFAULT_CSP
        assert "object-src 'none'" in DEFAULT_CSP
        assert "https://" not in DEFAULT_CSP
        assert "http://" not in DEFAULT_CSP

    def test_injects_security_headers_on_plain_http(self) -> None:
        asyncio.run(self._test_injects_security_headers_on_plain_http())

    async def _test_injects_security_headers_on_plain_http(self) -> None:
        mw = SecurityHeadersAndBodyLimitMiddleware(_echo_app(), max_body_bytes=1024)
        _, sent = await _run_mw(mw, body=b"{}")
        hdrs = _h(sent[0]["headers"])
        assert sent[0]["status"] == 200
        assert hdrs["content-security-policy"] == DEFAULT_CSP
        assert hdrs["x-frame-options"] == "DENY"
        assert hdrs["x-content-type-options"] == "nosniff"
        assert hdrs["referrer-policy"] == "same-origin"
        assert "camera=()" in hdrs["permissions-policy"]
        assert "strict-transport-security" not in hdrs
        assert hdrs["content-type"] == "application/json"
        assert sent[1]["body"] == b"{}"

    def test_hsts_only_on_https_or_forwarded_proto(self) -> None:
        asyncio.run(self._test_hsts_only_on_https_or_forwarded_proto())

    async def _test_hsts_only_on_https_or_forwarded_proto(self) -> None:
        mw = SecurityHeadersAndBodyLimitMiddleware(_echo_app(), max_body_bytes=1024)
        _, sent = await _run_mw(mw, scheme="https", body=b"x")
        hdrs = _h(sent[0]["headers"])
        assert hdrs["strict-transport-security"] == "max-age=31536000; includeSubDomains"

        _, sent2 = await _run_mw(
            mw,
            headers=[(b"x-forwarded-proto", b"https, http")],
            body=b"x",
        )
        assert "strict-transport-security" in _h(sent2[0]["headers"])

    def test_existing_header_not_overridden_and_custom_csp(self) -> None:
        asyncio.run(self._test_existing_header_not_overridden_and_custom_csp())

    async def _test_existing_header_not_overridden_and_custom_csp(self) -> None:
        mw = SecurityHeadersAndBodyLimitMiddleware(
            _echo_app(), max_body_bytes=1024, csp="default-src 'none'"
        )
        app = mw.app

        async def app2(scope: Any, receive: Any, send: Any) -> None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"x-frame-options", b"SAMEORIGIN")],
                }
            )
            await send({"type": "http.response.body", "body": b"", "more_body": False})

        mw.app = app2
        try:
            _, sent = await _run_mw(mw)
        finally:
            mw.app = app
        hdrs = _h(sent[0]["headers"])
        assert hdrs["x-frame-options"] == "SAMEORIGIN"
        assert hdrs["content-security-policy"] == "default-src 'none'"
        assert hdrs["x-content-type-options"] == "nosniff"

    def test_content_length_over_limit_returns_413_with_headers(self) -> None:
        asyncio.run(self._test_content_length_over_limit_returns_413_with_headers())

    async def _test_content_length_over_limit_returns_413_with_headers(self) -> None:
        mw = SecurityHeadersAndBodyLimitMiddleware(_echo_app(), max_body_bytes=1024)
        _, sent = await _run_mw(
            mw,
            scheme="https",
            headers=[(b"content-length", b"2048")],
            body=b"",
        )
        hdrs = _h(sent[0]["headers"])
        assert sent[0]["status"] == 413
        assert hdrs["cache-control"] == "no-store"
        assert hdrs["content-security-policy"] == DEFAULT_CSP
        assert "strict-transport-security" in hdrs
        assert b"413" not in sent[1]["body"]
        assert json.loads(sent[1]["body"])["detail"].count("1024") == 1

    def test_chunked_stream_over_limit_returns_413(self) -> None:
        asyncio.run(self._test_chunked_stream_over_limit_returns_413())

    async def _test_chunked_stream_over_limit_returns_413(self) -> None:
        mw = SecurityHeadersAndBodyLimitMiddleware(_echo_app(), max_body_bytes=1024)
        _, sent = await _run_mw(mw, body=b"a" * 2048)
        assert len(sent) == 2
        assert sent[0]["status"] == 413
        assert "x-content-type-options" in _h(sent[0]["headers"])

    def test_body_at_exact_limit_passes(self) -> None:
        asyncio.run(self._test_body_at_exact_limit_passes())

    async def _test_body_at_exact_limit_passes(self) -> None:
        mw = SecurityHeadersAndBodyLimitMiddleware(_echo_app(), max_body_bytes=1024)
        _, sent = await _run_mw(mw, body=b"a" * 1024)
        assert sent[0]["status"] == 200
        assert sent[1]["body"] == b"a" * 1024

    def test_non_http_scope_passes_through(self) -> None:
        asyncio.run(self._test_non_http_scope_passes_through())

    async def _test_non_http_scope_passes_through(self) -> None:
        mw = SecurityHeadersAndBodyLimitMiddleware(_echo_app(), max_body_bytes=1024)
        sent: list[dict[str, Any]] = []
        called: list[str] = []

        async def app(scope: Any, receive: Any, send: Any) -> None:
            called.append(str(scope.get("type")))

        mw.app = app
        try:

            async def receive() -> dict[str, Any]:
                return {"type": "lifespan.startup"}

            async def send(message: dict[str, Any]) -> None:
                sent.append(message)

            await mw({"type": "lifespan"}, receive, send)
        finally:
            mw.app = _echo_app()
        assert called == ["lifespan"]
        assert sent == []

    def test_resolve_max_body_bytes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert resolve_max_body_bytes() == DEFAULT_MAX_REQUEST_BODY_BYTES
        assert resolve_max_body_bytes(5000) == 5000
        assert resolve_max_body_bytes(1) == 1024
        monkeypatch.setenv("SMB_MAX_REQUEST_BODY_BYTES", "4096")
        assert resolve_max_body_bytes() == 4096
        monkeypatch.setenv("SMB_MAX_REQUEST_BODY_BYTES", "abc")
        assert resolve_max_body_bytes() == DEFAULT_MAX_REQUEST_BODY_BYTES
        monkeypatch.setenv("SMB_MAX_REQUEST_BODY_BYTES", "  ")
        assert resolve_max_body_bytes() == DEFAULT_MAX_REQUEST_BODY_BYTES


_VALID_SPEC = """
skill_id: stocked_not_selling
version: "1.0"
status: active
category: growth
title: 有货没卖动
target_decision: 是否调整铺货
shortest_business_chain:
  - stage_id: in_stock
    label: 在库
    description: 有库存
    primary_evidence_sources: [inventory]
  - stage_id: visible
    label: 可见
    description: 已上架
    primary_evidence_sources: [menu]
  - stage_id: sold
    label: 已售
    description: 有销量
    primary_evidence_sources: [sales]
grain_contract:
  required_dimensions: [store, sku_spec, channel, time_window]
field_contract:
  not_available_in_erp_v1: [陈列]
read_only_boundary:
  read_only: true
  auto_writeback_allowed: false
output_contract:
  required_sections:
    - current_judgment
    - case_evidence
    - strongest_alternative
    - priority_action
    - next_verification_and_flip_conditions
  allow_hold_no_action: true
retrieval_contract:
  summary: 按机制检索
deterministic_thresholds:
  low_sales_ratio_threshold: "0.35"
  normal_sales_ratio_floor: "0.70"
  price_premium_alert_pct: "15.0"
future_extensions:
  - skill_id: ext_v1
    title: 扩展
    shortest_business_chain: [a, b]
"""


def _write_spec(tmp_path: Path, text: str, name: str = "spec_v1.yaml") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _mutate(old: str, new: str) -> str:
    assert old in _VALID_SPEC
    return _VALID_SPEC.replace(old, new, 1)


class TestSkillSpec:
    def test_load_valid_spec(self, tmp_path: Path) -> None:
        spec = load_skill_spec(_write_spec(tmp_path, _VALID_SPEC))
        assert spec.skill_id == "stocked_not_selling"
        assert spec.read_only is True
        assert spec.auto_writeback_allowed is False
        assert [s.stage_id for s in spec.shortest_business_chain] == [
            "in_stock",
            "visible",
            "sold",
        ]
        assert spec.shortest_business_chain[0].primary_evidence_sources == ("inventory",)
        assert spec.required_grain_dimensions == ("store", "sku_spec", "channel", "time_window")
        assert spec.low_sales_ratio_threshold == Decimal("0.35")
        assert spec.price_premium_alert_pct == Decimal("15.0")
        assert spec.not_available_in_erp_v1 == ("陈列",)
        assert spec.future_extensions[0].status == "planned_after_v1"
        assert spec.retrieval_summary == "按机制检索"

    def test_to_summary_dict_serializes_nested(self, tmp_path: Path) -> None:
        d = load_skill_spec(_write_spec(tmp_path, _VALID_SPEC)).to_summary_dict()
        assert d["read_only"] is True
        assert d["auto_writeback_allowed"] is False
        assert d["shortest_business_chain"][1]["stage_id"] == "visible"
        assert d["future_extensions"][0]["shortest_business_chain"] == ["a", "b"]
        assert d["required_grain_dimensions"][-1] == "time_window"

    def test_missing_required_field_rejected(self, tmp_path: Path) -> None:
        path = _write_spec(tmp_path, _mutate("target_decision: 是否调整铺货\n", ""))
        with pytest.raises(DiagnosisSpecError, match="缺少必填字段 target_decision"):
            load_skill_spec(path)

    def test_read_only_boundary_enforced(self, tmp_path: Path) -> None:
        path = _write_spec(tmp_path, _mutate("  read_only: true", "  read_only: false"))
        with pytest.raises(DiagnosisSpecError, match="read_only"):
            load_skill_spec(path)
        path2 = _write_spec(
            tmp_path,
            _mutate("auto_writeback_allowed: false", "auto_writeback_allowed: true"),
            "spec_v2.yaml",
        )
        with pytest.raises(DiagnosisSpecError, match="auto_writeback_allowed"):
            load_skill_spec(path2)

    def test_output_contract_requires_five_sections_and_hold(self, tmp_path: Path) -> None:
        path = _write_spec(tmp_path, _mutate("    - case_evidence\n", ""))
        with pytest.raises(DiagnosisSpecError, match="固定五段"):
            load_skill_spec(path)
        path2 = _write_spec(
            tmp_path,
            _mutate("allow_hold_no_action: true", "allow_hold_no_action: false"),
            "spec_v3.yaml",
        )
        with pytest.raises(DiagnosisSpecError, match="先不处理"):
            load_skill_spec(path2)

    def test_grain_and_chain_contract_enforced(self, tmp_path: Path) -> None:
        path = _write_spec(tmp_path, _mutate("[store, sku_spec, channel, time_window]", "[store]"))
        with pytest.raises(DiagnosisSpecError, match="required_dimensions"):
            load_skill_spec(path)
        path2 = _write_spec(
            tmp_path,
            _mutate(
                "  - stage_id: sold\n    label: 已售\n    description: 有销量\n"
                "    primary_evidence_sources: [sales]\n",
                "",
            ),
            "spec_v4.yaml",
        )
        with pytest.raises(DiagnosisSpecError, match="至少需包含 3 个业务环节"):
            load_skill_spec(path2)

    def test_default_thresholds_when_absent(self, tmp_path: Path) -> None:
        text = _VALID_SPEC.replace(
            '  low_sales_ratio_threshold: "0.35"\n  normal_sales_ratio_floor: "0.70"\n'
            '  price_premium_alert_pct: "15.0"\n',
            "",
        )
        spec = load_skill_spec(_write_spec(tmp_path, text))
        assert spec.low_sales_ratio_threshold == Decimal("0.35")
        assert spec.normal_sales_ratio_floor == Decimal("0.70")
        assert spec.price_premium_alert_pct == Decimal("15.0")

    def test_duplicate_key_rejected(self, tmp_path: Path) -> None:
        path = _write_spec(tmp_path, _mutate("status: active", "status: active\nstatus: draft"))
        with pytest.raises(DiagnosisSpecError, match="duplicate YAML key"):
            load_strict_yaml(path)

    def test_alias_rejected(self, tmp_path: Path) -> None:
        anchored = _mutate(
            "    primary_evidence_sources: [inventory]",
            "    primary_evidence_sources: &inv [inventory]",
        )
        path = _write_spec(
            tmp_path,
            anchored.replace(
                "    primary_evidence_sources: [sales]", "    primary_evidence_sources: *inv"
            ),
        )
        with pytest.raises(DiagnosisSpecError, match="aliases/anchors are forbidden"):
            load_strict_yaml(path)

    def test_unreadable_and_non_mapping_top_level(self, tmp_path: Path) -> None:
        with pytest.raises(DiagnosisSpecError, match="无法读取诊断规范文件"):
            load_strict_yaml(tmp_path / "missing.yaml")
        path = _write_spec(tmp_path, "- a\n- b\n")
        with pytest.raises(DiagnosisSpecError, match="顶层必须为映射对象"):
            load_strict_yaml(path)

    def test_list_registered_skills_skips_non_skill_files(self, tmp_path: Path) -> None:
        _write_spec(tmp_path, _VALID_SPEC, "a_v1.yaml")
        (tmp_path / "cases_v1.yaml").write_text("cases: []\n", encoding="utf-8")
        (tmp_path / "notes.yaml").write_text("skill_id: x\n", encoding="utf-8")
        specs = list_registered_skills(tmp_path)
        assert len(specs) == 1
        assert specs[0].skill_id == "stocked_not_selling"
        assert list_registered_skills(tmp_path / "empty") == ()


_VEC = {"orderable": "pass", "visible": "fail", "sold": "weak"}


def _case(
    cid: str,
    *,
    skill_id: str = "sns",
    broken_stage: str = "visible",
    vec: dict[str, str] | None = None,
    channel: str = "any",
    gap: bool = False,
    keywords: tuple[str, ...] = (),
    **kw: Any,
) -> MechanismCaseRecord:
    return MechanismCaseRecord(
        case_id=cid,
        skill_id=skill_id,
        title=f"title-{cid}",
        data_authenticity="simulated",
        broken_stage=broken_stage,
        stage_vector=vec if vec is not None else dict(_VEC),
        channel_pattern=channel,
        has_unmapped_gap=gap,
        keywords_for_baseline_only=keywords,
        candidate_explanation="exp",
        expected_if_true="ift",
        falsified_by="fb",
        recommended_low_cost_check="chk",
        source_ref="ref",
        **kw,
    )


def _sig(
    *,
    skill_id: str = "sns",
    broken_stage: str = "visible",
    vec: dict[str, str] | None = None,
    channel: str = "offline",
    gap: bool = False,
) -> MechanismSignature:
    return MechanismSignature(
        skill_id=skill_id,
        broken_stage=broken_stage,
        stage_vector=vec if vec is not None else dict(_VEC),
        channel_pattern=channel,
        has_unmapped_gap=gap,
    )


_CASES_YAML = """
data_authenticity: simulated
cases:
  - case_id: c1
    skill_id: sns
    title: 案例一
    mechanism_signature:
      broken_stage: visible
      stage_vector: {orderable: pass, visible: fail}
      has_unmapped_gap: false
    domain_tags: {channel_pattern: any}
    keywords_for_baseline_only: [大窑]
    candidate_explanation: e1
    expected_if_true: i1
    falsified_by: f1
    recommended_low_cost_check: k1
    source_ref: r1
  - case_id: c2
    skill_id: sns
    title: 案例二
    mechanism_signature:
      broken_stage: visible
      stage_vector: {orderable: pass, visible: fail}
    keywords_for_baseline_only: [陈列]
    usage: hypothesis_only
    is_fact_override: false
"""


class TestCaseRetrieval:
    def test_record_enforces_hypothesis_only_redline(self) -> None:
        with pytest.raises(DiagnosisSpecError, match="防覆写红线"):
            _case("x", usage="fact")
        with pytest.raises(DiagnosisSpecError, match="防覆写红线"):
            _case("y", is_fact_override=True)

    def test_load_mechanism_cases(self, tmp_path: Path) -> None:
        path = tmp_path / "cases.yaml"
        path.write_text(_CASES_YAML, encoding="utf-8")
        records = load_mechanism_cases(path)
        assert [r.case_id for r in records] == ["c1", "c2"]
        assert records[0].stage_vector == {"orderable": "pass", "visible": "fail"}
        assert records[0].channel_pattern == "any"
        assert records[0].data_authenticity == "simulated"
        assert records[1].keywords_for_baseline_only == ("陈列",)
        assert all(r.usage == "hypothesis_only" for r in records)

    def test_load_mechanism_cases_rejects_bad_shapes(self, tmp_path: Path) -> None:
        path = tmp_path / "cases.yaml"
        path.write_text("cases: []\n", encoding="utf-8")
        with pytest.raises(DiagnosisSpecError, match="非空列表"):
            load_mechanism_cases(path)

        path.write_text(_CASES_YAML.replace("case_id: c2", "case_id: c1"), encoding="utf-8")
        with pytest.raises(DiagnosisSpecError, match="case_id 缺失或重复"):
            load_mechanism_cases(path)

        path.write_text("cases:\n  - case_id: c1\n", encoding="utf-8")
        with pytest.raises(DiagnosisSpecError, match="缺少 mechanism_signature"):
            load_mechanism_cases(path)

        path.write_text(
            "cases:\n  - case_id: c1\n    mechanism_signature: {broken_stage: visible}\n",
            encoding="utf-8",
        )
        with pytest.raises(DiagnosisSpecError, match="缺少 stage_vector"):
            load_mechanism_cases(path)

        path.write_text("cases:\n  - foo\n", encoding="utf-8")
        with pytest.raises(DiagnosisSpecError, match="必须为映射对象"):
            load_mechanism_cases(path)

    def test_score_exact_match_and_different_skill(self) -> None:
        sig = _sig()
        case = _case("c1")
        score, reasons = _score_mechanism_match(sig, case)
        assert score == 1.0
        assert "同故障环节(visible)" in reasons
        assert _score_mechanism_match(sig, _case("c2", skill_id="other")) == (0.0, [])
        assert _score_mechanism_match(_sig(broken_stage="none_detected"), case) == (0.0, [])

    def test_orderable_entry_case_is_isolated_from_downstream_queries(self) -> None:
        entry = _case("entry", broken_stage="orderable", vec={"orderable": "fail"})
        assert _score_mechanism_match(_sig(), entry) == (0.0, [])
        assert _score_mechanism_match(_sig(broken_stage="visible_price_demand"), entry) == (0.0, [])
        assert _score_mechanism_match(
            _sig(broken_stage="orderable"), _case("down", broken_stage="sold")
        ) == (0.0, [])
        s, r = _score_mechanism_match(
            _sig(broken_stage="orderable", vec={"orderable": "fail"}), entry
        )
        assert s > 0.5
        assert "同故障环节(orderable)" in r

    def test_visible_price_demand_maps_to_downstream_and_pending_to_gap(self) -> None:
        sold = _case("sold", broken_stage="sold")
        s, r = _score_mechanism_match(_sig(broken_stage="visible_price_demand"), sold)
        assert s > 0.5
        assert "下游分流环节(sold)" in r[0]
        gap_case = _case("gap", broken_stage="visible", gap=True)
        s2, r2 = _score_mechanism_match(_sig(broken_stage="pending_verification"), gap_case)
        assert "同属数据/映射缺失待核机制" in r2
        assert s2 >= 0.45

    def test_stage_state_compatibility(self) -> None:
        assert _stage_state_compatible("any", "fail") == 0.7
        assert _stage_state_compatible("fail", "fail") == 1.0
        assert _stage_state_compatible("unknown", "unknown_pending") == 1.0
        assert _stage_state_compatible("fail", "weak") == 0.4
        assert _stage_state_compatible("weak", "fail") == 0.4
        assert _stage_state_compatible("pass", "fail") == 0.0

    def test_vector_channel_and_gap_weights(self) -> None:
        vec = {"orderable": "pass", "visible": "fail"}
        base = _case("c", vec=vec, channel="offline", gap=False)
        score, reasons = _score_mechanism_match(_sig(vec=vec), base)
        assert score == 1.0
        assert "渠道机制兼容(offline)" in reasons
        assert "链态吻合:orderable=pass,visible=fail" in reasons

        chan_any = _case("c", vec=vec, channel="any", gap=False)
        assert _score_mechanism_match(_sig(vec=vec), chan_any)[0] == 1.0

        chan_mismatch = _case("c", vec=vec, channel="online", gap=False)
        assert _score_mechanism_match(_sig(vec=vec), chan_mismatch)[0] == 0.9

        gap_mismatch = _case("c", vec=vec, channel="offline", gap=True)
        assert _score_mechanism_match(_sig(vec=vec), gap_mismatch)[0] == 0.95

    def test_retrieve_by_mechanism_top_k_and_min_score(self) -> None:
        exact = _case("exact")
        partial = _case("partial", vec={"orderable": "pass", "visible": "fail"}, channel="online")
        other = _case("other", skill_id="x")
        cases = (other, partial, exact)
        got = retrieve_cases_by_mechanism(_sig(), cases)
        assert [c.case_id for c in got] == ["exact", "partial"]
        assert got[0].match_score == 1.0
        assert got[0].usage == "hypothesis_only"
        assert got[0].is_fact_override is False
        assert got[0].candidate_explanation == "exp"
        assert retrieve_cases_by_mechanism(_sig(), cases, top_k=1)[0].case_id == "exact"
        assert retrieve_cases_by_mechanism(_sig(), cases, min_score=0.99)[0].case_id == "exact"
        assert retrieve_cases_by_mechanism(_sig(), cases, top_k=0)[0].case_id == "exact"
        assert "other" not in {c.case_id for c in got}

    def test_retrieve_ties_sorted_by_case_id(self) -> None:
        cases = (_case("b"), _case("a"))
        got = retrieve_cases_by_mechanism(_sig(), cases)
        assert [c.case_id for c in got] == ["a", "b"]

    def test_keyword_baseline(self) -> None:
        c1 = _case("c1", keywords=("大窑", "陈列"))
        c2 = _case("c2", keywords=("大窑",))
        got = retrieve_cases_by_keyword_baseline("大窑陈列问题", (c1, c2))
        assert [g["case_id"] for g in got] == ["c1"]
        assert got[0]["keyword_hits"] == ["大窑", "陈列"]
        assert got[0]["hit_count"] == 2
        assert got[0]["broken_stage"] == "visible"
        got2 = retrieve_cases_by_keyword_baseline("大窑", (c1, c2), top_k=5)
        assert [g["case_id"] for g in got2] == ["c1", "c2"]
        assert retrieve_cases_by_keyword_baseline("无关", (c1, c2)) == ()
