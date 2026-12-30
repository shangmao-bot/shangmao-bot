"""订单分析使用离线 HTTP 替身，覆盖付费前检查、逐块关停、失败与用量。"""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from shangmao.api import cloud_advisor, order_deepseek
from shangmao.auth.viewer import ViewerContext

_TENANT = "test_orders"
_VIEWER = ViewerContext(_TENANT, "buyer", "boss", is_demo=False, auth_method="session")
_URL = "https://api.deepseek.com/v1"
_FLASH = "deepseek-flash"
_PRO = "deepseek-v4-pro"


def test_deepseek_setup_matches_official_order_endpoint_and_flash():
    provider = cloud_advisor.ALLOWED_BYOK_PROVIDERS["deepseek"]
    assert provider["base_url"] == _URL
    assert provider["default_model"] == _FLASH


def _tasks(n=1):
    return [
        {"id": str(i), "text": "甲店要乙货", "parties": ["甲店", "乙店"], "skus": ["甲货", "乙货"]}
        for i in range(n)
    ]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """保持生产 URL 校验，替换真实 DNS、凭据、数据库和 HTTP 传输。"""
    settings = {
        "key": uuid4().hex,
        "provider": "deepseek",
        "url": _URL,
        "enabled": True,
        "requests": [],
        "pins": [],
        "reads": [],
        "change": None,
    }

    def session(tenant, user, role):
        assert (tenant, user, role) == (_TENANT, "buyer", "boss")
        return nullcontext()

    def config(_session, tenant):
        return cloud_advisor.CloudAdvisorConfigRow(
            tenant_id=tenant,
            byok_enabled=settings["enabled"],
            byok_provider=settings["provider"],
            byok_base_url=settings["url"],
            byok_model="unrelated-advisor-model",
        )

    def key(tenant, *, config_dir):
        settings["reads"].append((tenant, config_dir))
        return settings["key"]

    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == _URL + "/chat/completions"
        assert request.headers["Authorization"] == "Bearer " + settings["key"]
        body = json.loads(request.content)
        settings["requests"].append(body)
        tasks = json.loads(body["messages"][1]["content"])
        rows = [
            {"id": t["id"], "kind": "销售", "party": 0, "sku": 1, "flag": "正常"}
            for t in reversed(tasks)
        ]
        choice = {
            "message": {"content": json.dumps({"rows": rows})},
            "finish_reason": "stop",
        }
        if settings["change"]:
            settings["change"](choice)
        return httpx.Response(
            200,
            json={
                "choices": [choice],
                "usage": {"prompt_tokens": 100, "completion_tokens": 80},
            },
        )

    real_pin = cloud_advisor._make_pinned_client
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:

        def pin(base_url, **kwargs):
            settings["pins"].append(base_url)
            assert kwargs["tenant_id"] == _TENANT
            assert kwargs["config_dir"] == tmp_path
            assert kwargs["allowed_hosts"] == ("api.deepseek.com",)
            return real_pin(base_url, http_client=client, **kwargs)

        monkeypatch.setattr(cloud_advisor, "_make_pinned_client", pin)
        monkeypatch.setattr(order_deepseek, "http_readonly_rls_session", session)
        monkeypatch.setattr(cloud_advisor, "load_cloud_advisor_config", config)
        monkeypatch.setattr(cloud_advisor, "read_tenant_byok_secret", key)
        monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
        yield settings


def _run(path: Path, tasks, model=_FLASH, *, identity=None, viewer=_VIEWER):
    if identity is None:
        identity = order_deepseek.cloud_identity(_TENANT, path, viewer=viewer)
    return order_deepseek.analyze_cloud(
        _TENANT,
        path,
        model,
        tasks,
        viewer=viewer,
        expected_identity=identity,
    )


@pytest.mark.parametrize(("model", "inp", "out"), [(_FLASH, 2, 8), (_PRO, 9, 27)])
def test_order_preview_is_offline_and_matches_every_sent_chunk(fake, tmp_path, model, inp, out):
    tasks = _tasks(65)
    quote = order_deepseek.quote(model, tasks)
    assert quote["requests"] == 3
    assert Decimal(quote["estimated_cny"]) == (
        Decimal(quote["input_tokens"] * inp + quote["output_tokens"] * out) / 1_000_000
    ).quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
    assert not fake["reads"]
    assert not order_deepseek.check_cloud(_TENANT, tmp_path, viewer=_VIEWER)
    assert not fake["pins"]
    assert not fake["requests"]
    rows, usage = _run(tmp_path, tasks, model)
    assert usage == {"requests": 3, "prompt_tokens": 300, "completion_tokens": 240}
    assert sorted(int(r["id"]) for r in rows) == list(range(len(tasks)))
    assert set(fake["reads"]) == {(_TENANT, tmp_path)}
    assert fake["pins"] == [_URL] * 3
    all_inputs = []
    assert sum(b["max_tokens"] for b in fake["requests"]) == quote["output_tokens"]
    for body in fake["requests"]:
        assert body["model"] == model
        assert body["thinking"] == {"type": "disabled"}
        assert body["response_format"] == {"type": "json_object"}
        assert _TENANT not in str(body)
        assert fake["key"] not in str(body)
        all_inputs.extend(json.loads(body["messages"][1]["content"]))
    assert all_inputs == tasks


@pytest.mark.parametrize(
    "fields",
    [
        {"provider": "custom"},
        {"provider": "qwen"},
        {"enabled": False},
        {"url": "https://evil.test"},
        {"url": _URL + "?url=x"},
        {"url": "https://api.deepseek.com.evil.test/v1"},
        {"key": ""},
    ],
)
def test_unavailable_or_non_deepseek_key_is_never_sent(fake, fields, tmp_path):
    fake.update(fields)
    assert order_deepseek.check_cloud(_TENANT, tmp_path, viewer=_VIEWER)
    assert not order_deepseek.cloud_identity(_TENANT, tmp_path, viewer=_VIEWER)
    assert not _run(tmp_path, _tasks())[0]
    assert not fake["pins"]


@pytest.mark.parametrize(
    "fields",
    [
        {"tenant_id": "other"},
        {"is_demo": True},
        {"auth_method": "api_token"},
        {"role": "finance"},
        {"read_only_token": True},
    ],
)
def test_web_viewer_checked_before_secret(fake, fields, tmp_path):
    assert not _run(tmp_path, _tasks(), viewer=replace(_VIEWER, **fields))[0]
    assert not fake["pins"]
    assert not fake["reads"]


@pytest.mark.parametrize("bad", ["key", "lock", "tenant", "provider"])
def test_revoke_between_chunks_stops_before_next_request(fake, tmp_path, monkeypatch, bad):
    def revoke(choice):
        if bad == "key":
            fake["key"] = uuid4().hex
        elif bad == "lock":
            monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
        elif bad == "tenant":
            (tmp_path / "customers" / _TENANT).mkdir(parents=True)
        else:
            fake["provider"] = "qwen"

    fake["change"] = revoke
    rows, usage = _run(tmp_path, _tasks(65))
    assert len(rows) == 32
    assert usage["requests"] == 1
    assert len(fake["pins"]) == 1


@pytest.mark.parametrize("bad", ["blank", "length", "duplicate", "bool", "extra", "timeout"])
def test_invalid_output_or_timeout_never_retries_or_returns_raw_data(fake, tmp_path, bad, caplog):
    def corrupt(choice):
        message = choice["message"]
        data = json.loads(message["content"])
        if bad == "timeout":
            raise httpx.ReadTimeout(fake["key"])
        if bad == "blank":
            message["content"] = " "
            return
        if bad == "length":
            choice["finish_reason"] = "length"
        if bad == "duplicate":
            data["rows"][0]["id"] = data["rows"][1]["id"]
        if bad == "bool":
            data["rows"][0]["party"] = True
        if bad == "extra":
            data["rows"][0]["comment"] = fake["key"]
        message["content"] = json.dumps(data)

    fake["change"] = corrupt
    rows, usage = _run(tmp_path, _tasks(65))
    assert not rows
    assert usage["requests"] == 1
    assert len(fake["requests"]) == 1
    assert usage["prompt_tokens"] == (0 if bad == "timeout" else 100)
    assert fake["key"] not in caplog.text


def test_preflight_rejects_changed_key_unknown_model_or_extra_fields(fake, tmp_path):
    identity = order_deepseek.cloud_identity(_TENANT, tmp_path, viewer=_VIEWER)
    fake["key"] = uuid4().hex
    assert not _run(tmp_path, _tasks(), identity=identity)[0]
    for model, tasks in [
        ("deepseek-chat", _tasks()),
        (_FLASH, _tasks() * 2),
        (_PRO, [*_tasks(32), {**_tasks()[0], "id": "new", "price": 100}]),
    ]:
        with pytest.raises(ValueError, match=r"请选择 DeepSeek|订单脱敏"):
            order_deepseek.quote(model, tasks)
        with pytest.raises(ValueError, match=r"请选择 DeepSeek|订单脱敏"):
            _run(tmp_path, tasks, model)
    assert not fake["pins"]


def test_reject_local_text_before_even_resolving_dns(fake, tmp_path):
    tasks = _tasks()
    tasks[0]["text"] = "我方向乙厂进货，甲品7箱，整行224763分"
    with pytest.raises(ValueError, match="订单脱敏字段或序号异常"):
        _run(tmp_path, tasks)
    assert not fake["pins"]
    assert not fake["requests"]
