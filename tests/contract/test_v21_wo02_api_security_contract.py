"""V21-WO-02 契约测试：preview-rule 安全门禁、/d 防预取误消费、AI 零外传 Fail-Closed 强检。"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.demo import seed_demo
from shangmao.modules.composer import compose_module_from_prompt
from shangmao.v2_config import ConfigCandidate, compile_config, write_lock_file

pytestmark = pytest.mark.contract

STRONG_SECRET = "v21-wo02-contract-link-secret-0123456789"


def _basic(user: str, pw: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def test_preview_rule_enforces_not_demo_csrf_whitelist_and_redos(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo02-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", STRONG_SECRET)
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    with seed.session() as session, session.begin():
        seed_demo(session)

    app = create_app(local_identity=(seed.tenant_id, "boss-1", "boss"))
    hdr = _basic("boss-1", "wo02-pass")
    valid_spec = {
        "link_type": "SETTLES_DOCUMENT",
        "matcher_kind": "exact_doc_no",
        "target_doc_type": "sales_order",
    }

    with TestClient(app) as client:
        # 1) 演示模式禁止调用 preview-rule
        r_demo = client.post(
            "/api/workbench/ontology/preview-rule?demo=1",
            headers={"X-SMB-CSRF": "1"},
            json={"rule_spec": valid_spec},
        )
        assert r_demo.status_code == 403

        # 2) 缺少 X-SMB-CSRF 拒绝
        r_nocsrf = client.post(
            "/api/workbench/ontology/preview-rule",
            headers=hdr,
            json={"rule_spec": valid_spec},
        )
        assert r_nocsrf.status_code == 403

        # 3) 跨站 Origin 拒绝
        r_cross = client.post(
            "/api/workbench/ontology/preview-rule",
            headers={**hdr, "X-SMB-CSRF": "1", "Origin": "https://evil.example"},
            json={"rule_spec": valid_spec},
        )
        assert r_cross.status_code == 403

        # 4) 非法 target_doc_type 不再 KeyError 500，返回 400
        r_bad_type = client.post(
            "/api/workbench/ontology/preview-rule",
            headers={**hdr, "X-SMB-CSRF": "1"},
            json={
                "rule_spec": {
                    "link_type": "SETTLES_DOCUMENT",
                    "matcher_kind": "exact_doc_no",
                    "target_doc_type": "settlement",
                }
            },
        )
        assert r_bad_type.status_code == 400

        # 5) ReDoS 恶意正则返回 400 阻断
        r_redos = client.post(
            "/api/workbench/ontology/preview-rule",
            headers={**hdr, "X-SMB-CSRF": "1"},
            json={
                "rule_spec": {
                    "link_type": "SETTLES_DOCUMENT",
                    "matcher_kind": "regex_normalize",
                    "pattern": "(a+)+$",
                    "replacement": "",
                    "target_doc_type": "sales_order",
                }
            },
        )
        assert r_redos.status_code == 400


def test_detail_link_blocks_prefetch_without_consuming_and_supports_post(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo02-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", STRONG_SECRET)
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    with seed.session() as session, session.begin():
        seed_demo(session)

    app = create_app(local_identity=(seed.tenant_id, "boss-1", "boss"))
    with TestClient(app) as client:
        # 签发一条演示原单短链
        issued = client.get("/api/workbench/detail-link?doc_ref=sales_order:DEMO-001&demo=1")
        assert issued.status_code == 200
        d_url = issued.json()["detail_url"]

        # 1) 浏览器预取与 IM 链接预览机器人被 403 阻断，且不消耗一次性票据
        r_pref1 = client.get(d_url, headers={"Purpose": "prefetch"})
        assert r_pref1.status_code == 403
        r_pref2 = client.get(d_url, headers={"Sec-Purpose": "prefetch;prerender"})
        assert r_pref2.status_code == 403
        r_bot = client.get(d_url, headers={"User-Agent": "Slackbot-LinkExpanding 1.0"})
        assert r_bot.status_code == 403

        # 2) 真实用户通过 POST /d 显式消费成功，并带防缓存头
        r_ok = client.post(d_url, headers={"X-SMB-CSRF": "1"})
        assert r_ok.status_code == 200
        assert "no-store" in r_ok.headers["cache-control"]
        assert "noindex" in r_ok.headers["x-robots-tag"]

        # 3) 二次消费返回 410
        assert client.get(d_url).status_code == 410


class _ForbidLLMGateway:
    """若任何代码路径尝试调用外部 LLM，直接断言失败。"""

    def chat(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("零外传策略生效时绝不允许调用外部 LLM！")


def test_ai_composer_enforces_v2_pure_on_premise_zero_egress(
    seed, as_role, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tenant = seed.tenant_id

    # 为当前租户编译并写入 pure_on_premise_template_only V2 参数锁
    tenant_dir = tmp_path / tenant
    compiled = compile_config(
        tenant_id=tenant,
        candidates=[
            ConfigCandidate(
                key="security.deployment_mode",
                value="pure_on_premise_template_only",
                layer="L1_security_and_safety_floor",
                source="q1_1",
                signoff_owner="boss",
                evidence_ref="SEC-01",
            )
        ],
        available_evidence_refs={"SEC-01"},
        allowed_signoff_owners={"boss"},
    )
    write_lock_file(compiled, tenant_dir)

    viewer = ViewerContext(tenant_id=tenant, user_id="boss-1", role="boss", is_demo=False)
    filters = CockpitFilters(
        period_start="2026-10-01", period_end="2026-11-01", as_of_date="2026-10-31"
    )

    with as_role(tenant, "boss-1", "boss") as session:
        # 1) 锁文件设为 pure_on_premise_template_only -> 即使注入了外部网关也绝不调用
        out = compose_module_from_prompt(
            session,
            viewer,
            filters,
            prompt="帮我做一个沉默预警门店和热销商品看板",
            gateway=_ForbidLLMGateway(),  # type: ignore[arg-type]
            config_dir=tmp_path,
        )
        assert out.engine == "offline_rule_fallback"
        assert "pure_on_premise_template_only" in out.fallback_notice

        # 2) 篡改锁文件完整性 -> Fail-Closed 拒绝外部 LLM
        lock_file = tenant_dir / "effective_config.lock.yaml"
        lock_file.write_text(
            lock_file.read_text(encoding="utf-8").replace(
                "pure_on_premise_template_only", "local_db_masked_domestic_api"
            ),
            encoding="utf-8",
        )
        out_tampered = compose_module_from_prompt(
            session,
            viewer,
            filters,
            prompt="帮我做一个库存缺货临期看板",
            gateway=_ForbidLLMGateway(),  # type: ignore[arg-type]
            config_dir=tmp_path,
        )
        assert out_tampered.engine == "offline_rule_fallback"
        assert "校验失败" in out_tampered.fallback_notice

        # 3) 全局 SMB_ZERO_EGRESS=1 开关 -> 无锁文件时同样 Fail-Closed 禁出网
        monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
        out_env = compose_module_from_prompt(
            session,
            viewer,
            filters,
            prompt="帮我做一个热销商品排行看板",
            gateway=_ForbidLLMGateway(),  # type: ignore[arg-type]
            config_dir=tmp_path / "empty_cfg",
        )
        assert out_env.engine == "offline_rule_fallback"
        assert "SMB_ZERO_EGRESS=1" in out_env.fallback_notice
