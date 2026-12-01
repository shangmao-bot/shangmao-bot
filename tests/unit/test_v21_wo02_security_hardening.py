"""V21-WO-02 单元测试：安全头、请求体上限、启动防呆、短链加固、ReDoS 与 ECharts 6.1.0。"""

from __future__ import annotations

import hashlib
import hmac
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from shangmao.api.app import create_app
from shangmao.config import Settings
from shangmao.ontology.links import RuleSpec, validate_safe_regex
from shangmao.security.signed_link import (
    MIN_LINK_SECRET_BYTES,
    sign_detail_link,
    verify_detail_link,
)
from shangmao.security.startup_guard import (
    StartupSecurityError,
    check_db_password_strength,
    is_loopback_host,
    validate_serve_startup,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit

STRONG_SECRET = "v21-wo02-strong-link-secret-0123456789abcdef"
STRONG_APP_PW = "StrongApp#2026!XyZ"
STRONG_SUPER_PW = "StrongSuper#2026!AbC"


def test_security_headers_csp_hsts_and_openapi_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.delenv("SMB_ENABLE_OPENAPI", raising=False)
    app = create_app()
    with TestClient(app) as client:
        for path in ("/healthz", "/", "/cockpit?demo=1", "/m?demo=1", "/v2?demo=1"):
            resp = client.get(path)
            assert resp.status_code == 200, path
            assert resp.headers["x-frame-options"] == "DENY"
            assert resp.headers["x-content-type-options"] == "nosniff"
            assert resp.headers["referrer-policy"] == "same-origin"
            csp = resp.headers["content-security-policy"]
            assert "script-src 'self'" in csp
            assert "script-src 'self' 'unsafe-inline'" not in csp
            assert "strict-transport-security" not in resp.headers

        # 反向代理 HTTPS 场景自动附带 HSTS
        https_resp = client.get("/healthz", headers={"X-Forwarded-Proto": "https"})
        assert "max-age=31536000" in https_resp.headers["strict-transport-security"]

        # 默认关闭 /openapi.json
        assert client.get("/openapi.json").status_code == 404

    # 生产环境即使设置 SMB_ENABLE_OPENAPI=1 亦强制关闭 /openapi.json
    monkeypatch.setenv("SMB_ENVIRONMENT", "prod")
    monkeypatch.setenv("SMB_ENABLE_OPENAPI", "1")
    prod_app = create_app()
    with TestClient(prod_app) as prod_client:
        assert prod_client.get("/openapi.json").status_code == 404


def test_request_body_size_limit_rejects_oversized_payload() -> None:
    app = create_app(max_body_bytes=2048)
    with TestClient(app) as client:
        oversized = b'{"x":"' + (b"a" * 3000) + b'"}'
        resp = client.post(
            "/im/wecom/callback",
            content=oversized,
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 413
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert "请求体超过大小上限" in resp.json()["detail"]


def test_db_password_guard_blocks_defaults_in_prod_and_lan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("::1")
    assert is_loopback_host("localhost")
    assert not is_loopback_host("0.0.0.0")
    assert not is_loopback_host("192.168.1.10")

    # 生产模式使用默认开发口令时，Settings 直接 Fail-Closed 拒绝构造
    monkeypatch.setenv("SMB_ENVIRONMENT", "prod")
    monkeypatch.delenv("SMB_PG_APP_PASSWORD", raising=False)
    monkeypatch.delenv("SMB_PG_SUPER_PASSWORD", raising=False)
    monkeypatch.delenv("SMB_DATABASE_URL", raising=False)
    monkeypatch.delenv("SMB_MIGRATION_DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="默认或已知弱口令"):
        Settings()

    # 配置高强度口令后 prod Settings 可正常通过
    monkeypatch.setenv("SMB_PG_APP_PASSWORD", STRONG_APP_PW)
    monkeypatch.setenv("SMB_PG_SUPER_PASSWORD", STRONG_SUPER_PW)
    prod_settings = Settings()
    assert check_db_password_strength(prod_settings.database_url, label="app") is None

    # 非回环监听（即使 environment=local）检测到默认口令立即拦截
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.delenv("SMB_PG_APP_PASSWORD", raising=False)
    monkeypatch.delenv("SMB_PG_SUPER_PASSWORD", raising=False)
    local_settings = Settings()
    with pytest.raises(StartupSecurityError, match="默认或已知弱口令"):
        validate_serve_startup(
            settings=local_settings,
            host="0.0.0.0",
            demo_mode=False,
            local_tenant=None,
        )


def test_demo_mode_remote_guard_enforces_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.delenv("SMB_DATABASE_URL", raising=False)
    monkeypatch.delenv("SMB_MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.setenv("SMB_PG_APP_PASSWORD", STRONG_APP_PW)
    monkeypatch.setenv("SMB_PG_SUPER_PASSWORD", STRONG_SUPER_PW)
    monkeypatch.setenv("SMB_LINK_SECRET", STRONG_SECRET)
    monkeypatch.delenv("SMB_DEMO_ALLOW_REMOTE", raising=False)
    monkeypatch.delenv("SMB_DEMO_ISOLATED_DB", raising=False)
    settings = Settings()

    # 1) 回环地址允许演示模式
    validate_serve_startup(
        settings=settings, host="127.0.0.1", demo_mode=True, local_tenant=None
    )

    # 2) 非回环地址默认拒绝演示模式
    with pytest.raises(StartupSecurityError, match="仅允许本机回环"):
        validate_serve_startup(
            settings=settings, host="0.0.0.0", demo_mode=True, local_tenant=None
        )

    # 3) 只开 SMB_DEMO_ALLOW_REMOTE=1 但未声明独立库仍拒绝
    monkeypatch.setenv("SMB_DEMO_ALLOW_REMOTE", "1")
    with pytest.raises(StartupSecurityError, match="SMB_DEMO_ISOLATED_DB"):
        validate_serve_startup(
            settings=settings, host="0.0.0.0", demo_mode=True, local_tenant=None
        )

    # 4) 声明独立库但同时挂载企业 --local-tenant 拒绝
    monkeypatch.setenv("SMB_DEMO_ISOLATED_DB", "1")
    with pytest.raises(StartupSecurityError, match="local-tenant"):
        validate_serve_startup(
            settings=settings, host="0.0.0.0", demo_mode=True, local_tenant="corp-a"
        )

    # 5) 数据库检测到真实企业数据（混库）拒绝
    with pytest.raises(StartupSecurityError, match="混库"):
        validate_serve_startup(
            settings=settings,
            host="0.0.0.0",
            demo_mode=True,
            local_tenant=None,
            has_non_demo_data_fn=lambda: True,
        )

    # 6) 全部独立演示条件满足时放行
    validate_serve_startup(
        settings=settings,
        host="0.0.0.0",
        demo_mode=True,
        local_tenant=None,
        has_non_demo_data_fn=lambda: False,
    )


def test_signed_link_rejects_short_secret_and_legacy_nonceless_sig(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SMB_LINK_SECRET", "short-key-under-32-bytes")
    assert len("short-key-under-32-bytes".encode("utf-8")) < MIN_LINK_SECRET_BYTES
    with pytest.raises(RuntimeError, match="长度不足"):
        sign_detail_link("/d", "sales_order:S-1")
    assert not verify_detail_link(
        "sales_order:S-1", int(time.time()) + 60, "0" * 32 + "." + "a" * 64
    )

    monkeypatch.setenv("SMB_LINK_SECRET", STRONG_SECRET)
    link = sign_detail_link("/d", "sales_order:S-1", ttl_seconds=60)
    qs = parse_qs(urlparse(link).query)
    assert verify_detail_link(qs["doc"][0], int(qs["exp"][0]), qs["sig"][0])

    # 构造旧版无 nonce 签名 -> 必须被拒绝
    exp = int(time.time()) + 60
    legacy_sig = hmac.new(
        STRONG_SECRET.encode("utf-8"),
        f"sales_order:S-1|{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert not verify_detail_link("sales_order:S-1", exp, legacy_sig)


def test_regex_redos_and_target_doc_type_validation() -> None:
    # 合法业务正则放行
    pat = validate_safe_regex(r"^(?:CK|SO)-(\d{1,12})$", r"\1")
    assert pat.sub(r"\1", "CK-2026001") == "2026001"

    # 典型 ReDoS / 超长 / 反向引用 / 前后瞻全部阻断
    malicious_patterns = [
        r"(a+)+$",
        r"(a*)*b",
        r"(.+)+x",
        r"(a|aa)+$",
        r".*.*foo",
        r"(\w+)\1",
        r"(?=foo)bar",
        r"a{1,200}",
        "a" * 129,
        r"[unclosed",
    ]
    for bad in malicious_patterns:
        with pytest.raises(ValueError):
            validate_safe_regex(bad)

    # SETTLES_DOCUMENT 传非法 target_doc_type 抛 ValueError 而非 KeyError
    with pytest.raises(ValueError, match="target_doc_type"):
        RuleSpec.model_validate(
            {
                "link_type": "SETTLES_DOCUMENT",
                "matcher_kind": "exact_doc_no",
                "target_doc_type": "settlement",
            }
        )


def test_echarts_upgraded_to_6_1_0_and_chart_xss_escaping() -> None:
    ec_path = REPO_ROOT / "src/shangmao/api/static/cockpit/echarts.min.js"
    notices = (
        REPO_ROOT / "src/shangmao/api/static/cockpit/THIRD_PARTY_NOTICES.txt"
    ).read_text(encoding="utf-8")
    assert '"6.1.0"' in ec_path.read_text(encoding="utf-8")
    assert "Apache ECharts 6.1.0" in notices

    # 若本机装有 node，实跑 charts.js 与 mobile_charts.js 对 XSS 载荷的转义与 richText 强制检查
    if shutil.which("node"):
        script = r"""
        const fs = require("fs");
        const vm = require("vm");
        const ec = require("./src/shangmao/api/static/cockpit/echarts.min.js");
        if (ec.version !== "6.1.0") throw new Error("unexpected echarts version: " + ec.version);

        let capturedOpt = null;
        const fakeCtx = {
          window: {},
          document: {
            createElement: (tag) => ({
              tagName: tag, style: {}, children: [],
              appendChild(c) { this.children.push(c); return c; },
              replaceChildren() { this.children = []; },
              setAttribute() {},
              addEventListener() {},
            }),
            createElementNS: () => ({
              style: {}, setAttribute() {}, appendChild() {}, addEventListener() {},
            }),
            body: { appendChild() {} },
          },
          addEventListener() {},
          echarts: {
            init: () => ({
              setOption(opt) { capturedOpt = opt; },
              isDisposed: () => false,
              dispose() {},
              resize() {},
            }),
            graphic: { LinearGradient: function() {} },
          },
        };
        fakeCtx.window = fakeCtx;
        const chartSrc = fs.readFileSync("./src/shangmao/api/static/cockpit/charts.js", "utf8");
        vm.runInNewContext(chartSrc, fakeCtx);
        const C = fakeCtx.SMBCharts;
        const payload = '<img src=x onerror="alert(1)">{evil|tag}';
        const host = { innerHTML: "", style: {} };
        C.barLine(host, {
          rows: [{ label: payload, barValue: 1000, lineValue: 5 }],
          barName: payload,
          lineName: payload,
          lineColor: 'red;background-image:url(javascript:alert(1))',
        });
        const tipHtml = capturedOpt.tooltip.formatter([{ dataIndex: 0 }]);
        if (tipHtml.includes("<img") || tipHtml.includes("javascript:")) {
          throw new Error("XSS not escaped in barLine tooltip: " + tipHtml);
        }
        const legTxt = capturedOpt.legend.formatter(payload);
        if (legTxt.includes("{") || legTxt.includes("}")) {
          throw new Error("Rich text braces not stripped in legend: " + legTxt);
        }
        if (C.safeColor('red;x:url(1)', '#111') !== '#111') {
          throw new Error("safeColor did not reject CSS injection");
        }
        """
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
