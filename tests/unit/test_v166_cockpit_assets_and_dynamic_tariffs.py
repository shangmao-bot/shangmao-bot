"""v1.6.6 止血热修回归：统一构建清单防缓存、分级 409、微信 X5 防死循环与动态扣分单价。"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shangmao.api import cloud_advisor, cockpit_assets, cockpit_routes
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric, AdvisorSignal

pytestmark = pytest.mark.unit

_STATIC_COCKPIT = (
    Path(__file__).resolve().parents[2] / "src" / "shangmao" / "api" / "static" / "cockpit"
)


def _boss_viewer() -> ViewerContext:
    return ViewerContext(
        tenant_id="t_v166_test",
        user_id="u_boss_1",
        role="boss",
        display_name="老板测试",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )


def _dummy_draft() -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply="本期净销售 ¥39.62万，退货率 17.4%。",
        metrics=[AdvisorMetric(label="期间净销售额", value="39.62万", sub="")],
        bullets=["重点关注退货偏高门店。"],
        disclosure="本机账本直查",
    )


def test_v166_manifest_file_in_sync_and_shared_between_desktop_and_mobile() -> None:
    """磁盘唯一清单必须与实时静态文件哈希 100% 一致，电脑版与手机版严格共用同一 build_hash。"""
    assert cockpit_assets.MANIFEST_PATH.is_file()
    on_disk = json.loads(cockpit_assets.MANIFEST_PATH.read_text(encoding="utf-8"))
    computed = cockpit_assets.compute_cockpit_assets_manifest()
    assert on_disk == computed, (
        "cockpit_assets_manifest.json 已过期，请运行 write_cockpit_assets_manifest() 重新生成"
    )
    bh = cockpit_assets.get_cockpit_build_hash()
    assert bh == on_disk["build_hash"]

    app = create_app()
    client = TestClient(app)

    r_desk = client.get("/cockpit?demo=1")
    r_mob = client.get("/cockpit/m?demo=1")
    assert r_desk.status_code == 200
    assert r_mob.status_code == 200

    for label, resp in (("desktop", r_desk), ("mobile", r_mob)):
        cc = resp.headers.get("cache-control", "").lower()
        assert cc == "no-store", f"{label} HTML 必须禁止缓存（Cache-Control: no-store）"
        assert f'<meta name="smb-cockpit-build" content="{bh}">' in resp.text
        assert f'/static/cockpit/api.js?v={bh}"' in resp.text
        assert f'/static/cockpit/ai_advisor.js?v={bh}"' in resp.text
        assert f'/static/cockpit/ai_advisor.css?v={bh}"' in resp.text
        # 严格零内联脚本（遵守 script-src 'self' CSP）
        inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", resp.text, flags=re.IGNORECASE)
        assert not inline_scripts, f"{label} HTML 严禁出现内联 script"

    # 静态 JS/CSS 强制携带 Cache-Control: no-cache（保留 ETag 协商防升级滞留）
    for asset_url in (
        f"/static/cockpit/api.js?v={bh}",
        f"/static/cockpit/ai_advisor.js?v={bh}",
        f"/static/cockpit/ai_advisor.css?v={bh}",
    ):
        r_asset = client.get(asset_url)
        assert r_asset.status_code == 200
        assert "no-cache" in r_asset.headers.get("cache-control", "").lower()
        assert r_asset.headers.get("etag")

    # 回归 Windows StaticFiles 反斜杠路径（cockpit\\ai_advisor.js）同样必须下发 no-cache
    import asyncio

    static_mount = next(r for r in app.routes if getattr(r, "path", "") == "/static")
    static_app: Any = static_mount.app  # type: ignore[attr-defined]

    async def _fake_win_resp(_self: Any, _path: str, _scope: Any) -> Any:
        from starlette.responses import PlainTextResponse

        return PlainTextResponse("ok")

    orig_parent = static_app.__class__.__bases__[0]
    saved = orig_parent.get_response
    try:
        orig_parent.get_response = _fake_win_resp
        win_resp = asyncio.run(
            static_app.get_response(r"cockpit\ai_advisor.js", {"type": "http", "method": "GET"})
        )
        assert "no-cache" in win_resp.headers.get("cache-control", "").lower()
    finally:
        orig_parent.get_response = saved


def test_v166_old_cached_js_zero_credit_chat_graded_409_and_paid_job_exempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧缓存 JS 缺/错版本头时：聊天降本机 0 分、写接口 409、只读与取已付费结果永不 409。"""
    # 本用例使用内存 TestClient 与 monkeypatch 校验旧缓存降级路由，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    app = create_app()
    client = TestClient(app)
    viewer = _boss_viewer()
    bh = cockpit_assets.get_cockpit_build_hash()

    monkeypatch.setattr(cockpit_routes, "resolve_viewer", lambda *_a, **_kw: viewer)
    monkeypatch.setattr(cockpit_routes, "require_write_allowed", lambda *_a, **_kw: None)
    monkeypatch.setattr(cockpit_routes, "app_engine", lambda: object())

    from sqlalchemy.orm import Session

    @contextlib.contextmanager
    def _fake_session(*_a: Any, **_kw: Any):
        yield Session()

    from shangmao.api.cockpit_queries import CockpitFilters

    monkeypatch.setattr(cockpit_routes, "rls_session", _fake_session)
    monkeypatch.setattr(cockpit_routes, "http_readonly_rls_session", _fake_session)
    monkeypatch.setattr(
        cockpit_routes,
        "resolve_filters",
        lambda *_a, **_kw: CockpitFilters(
            period_start="2026-12-01",
            period_end="2027-01-01",
            as_of_date="2026-12-08",
        ),
    )

    class _FakePolishCtx:
        diagnosis_snapshot_candidate = None

    monkeypatch.setattr(
        cockpit_routes,
        "build_advisor_draft",
        lambda *_a, **_kw: (_dummy_draft(), _FakePolishCtx()),
    )

    active_cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=viewer.tenant_id,
        cloud_enabled=True,
        cloud_base_url="https://advisor.example.com",
        instance_id="inst_1234567890",
        principal_id="pr_1234567890",
        activated_at="2026-12-08T00:00:00Z",
        allowed_roles=("boss", "admin"),
        per_user_daily_credit_cap=2000,
    )
    monkeypatch.setattr(
        cloud_advisor, "load_cloud_advisor_config", lambda *_a, **_kw: active_cfg
    )
    monkeypatch.setattr(cloud_advisor, "get_user_daily_credits_used", lambda *_a, **_kw: 0)
    monkeypatch.setattr(
        cloud_advisor,
        "fetch_cloud_wallet",
        lambda *_a, **_kw: {
            "balance_credits": 1880,
            "tariff": {"standard": 12, "expert": 38},
        },
    )
    monkeypatch.setattr(cloud_advisor, "read_tenant_byok_secret", lambda *_a, **_kw: "")

    cloud_submit_called = {"count": 0}

    def _forbid_submit(*_a: Any, **_kw: Any) -> dict[str, Any]:
        cloud_submit_called["count"] += 1
        return {"job_token": "tok_new", "poll_after_ms": 1500}

    monkeypatch.setattr(cloud_advisor, "submit_cloud_advisor_job", _forbid_submit)

    # 1) 旧 v1.6.5 缓存 JS（缺 X-Cockpit-Build）发聊天：绝不调云端（0 分），降级本机直查 + 刷新提示
    r_old_chat = client.post(
        "/api/workbench/advisor/chat",
        headers={"X-SMB-CSRF": "1"},
        json={"message": "测试", "advisor_channel": "auto"},
    )
    assert r_old_chat.status_code == 200
    assert cloud_submit_called["count"] == 0, "旧缓存 JS 绝不允许发起云端付费任务"
    body_old = r_old_chat.json()
    assert body_old["engine_mode"] == "deterministic"
    assert body_old["cloud_cta"]["kind"] == "client_assets_stale"
    assert body_old["cloud_cta"]["expected_build"] == bh
    assert r_old_chat.headers.get("X-Cockpit-Assets-Stale") == "1"
    assert r_old_chat.headers.get("X-Cockpit-Build-Expected") == bh

    # 2) 错误版本号同样绝不调云端
    r_mismatch_chat = client.post(
        "/api/workbench/advisor/chat",
        headers={"X-SMB-CSRF": "1", "X-Cockpit-Build": "0000000000000000"},
        json={"message": "测试", "advisor_channel": "cloud_expert"},
    )
    assert r_mismatch_chat.status_code == 200
    assert cloud_submit_called["count"] == 0

    assert r_mismatch_chat.json()["cloud_cta"]["kind"] == "client_assets_stale"
    assert r_mismatch_chat.headers["X-Cockpit-Assets-Stale"] == "1"

    # 即使资源已更新，只有金额、没有适配的诊断指标也不得发起计费。
    r_empty = client.post(
        "/api/workbench/advisor/chat",
        headers={"X-SMB-CSRF": "1", "X-Cockpit-Build": bh},
        json={"message": "最近老店停购原因是什么", "advisor_channel": "cloud_expert"},
    )
    assert r_empty.status_code == 200
    assert r_empty.json()["route_decision"] == "local_free"
    assert r_empty.json()["cloud_cta"] is None
    assert cloud_submit_called["count"] == 0

    draft = _dummy_draft()
    draft.metrics.append(AdvisorMetric(
        label="销退率", value="17.4%",
        signal=AdvisorSignal(code="return_rate", denominator="gross_sales", high_risk=True),
    ))
    monkeypatch.setattr(
        cockpit_routes, "build_advisor_draft", lambda *_a, **_kw: (draft, _FakePolishCtx()),
    )

    # 3) 带正确 X-Cockpit-Build：复杂归因先出 0 分本机 + 确认条，确认签发凭证后才发起云端任务
    monkeypatch.setattr(cloud_advisor, "lookup_cloud_advisor_cache", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        cloud_advisor,
        "verify_and_consume_confirm_token",
        lambda *_a, **_kw: (True, "ok"),
    )
    r_confirm_chat = client.post(
        "/api/workbench/advisor/chat",
        headers={"X-SMB-CSRF": "1", "X-Cockpit-Build": bh},
        json={"message": "最近老店停购原因是什么", "advisor_channel": "cloud_expert"},
    )
    assert r_confirm_chat.status_code == 200
    assert cloud_submit_called["count"] == 0, "专家深度未点确认前严禁静默扣分"
    cta = r_confirm_chat.json()["cloud_cta"]
    assert cta["kind"] == "confirm_cloud_diagnosis"
    assert cta["expert_confirm_token"]

    r_ok_chat = client.post(
        "/api/workbench/advisor/chat",
        headers={"X-SMB-CSRF": "1", "X-Cockpit-Build": bh},
        json={
            "message": "最近老店停购原因是什么",
            "advisor_channel": "cloud_expert",
            "trigger_source": "user_confirmed",
            "confirm_token": cta["expert_confirm_token"],
            "confirm_message_id": cta["confirm_message_id"],
            "chosen_tier": "expert",
            "expected_config_version": cta["expected_config_version"],
        },
    )
    assert r_ok_chat.status_code == 200
    assert cloud_submit_called["count"] == 1
    assert r_ok_chat.json()["engine_mode"] == "cloud_expert_pending"

    # 4) 云端写/管理接口缺头或错头一律返回 409 client_assets_stale
    write_cases = [
        (
            "/api/workbench/advisor/cloud/activate",
            {"activation_code": "XJX-TEST-1234", "consent_accepted": True},
        ),
        ("/api/workbench/advisor/cloud/redeem", {"topup_code": "XJX-TP-1234"}),
        ("/api/workbench/advisor/cloud/settings", {"cloud_sensitive_signal_waiver": True}),
        (
            "/api/workbench/advisor/cloud/byok",
            {"enabled": False, "provider": "deepseek", "base_url": "", "model": ""},
        ),
        (
            "/api/workbench/advisor/cloud/byok-test",
            {"provider": "deepseek", "base_url": "", "model": ""},
        ),
    ]
    for path, payload in write_cases:
        r_409 = client.post(path, headers={"X-SMB-CSRF": "1"}, json=payload)
        assert r_409.status_code == 409, f"{path} 缺 X-Cockpit-Build 必须返回 409"
        detail = r_409.json()["detail"]
        assert detail["code"] == "client_assets_stale"
        assert detail["expected_build"] == bh
        assert r_409.headers.get("X-Cockpit-Build-Expected") == bh

    # 5) 只读 status 接口永不 409，同时透传动态可调单价 tariffs 与过期提示头
    r_status_stale = client.get(
        "/api/workbench/advisor/cloud/status",
        headers={"X-SMB-CSRF": "1", "X-Cockpit-Build": "stale0000"},
    )
    assert r_status_stale.status_code == 200
    assert r_status_stale.headers.get("X-Cockpit-Assets-Stale") == "1"
    st_json = r_status_stale.json()
    assert st_json["cockpit_build"] == bh
    assert st_json["tariffs"] == {"standard": 12, "expert": 38}

    # 6) 已付费结果拉取接口 /cloud/jobs/{token} 永不 409（即便旧版头缺失也放行取回）
    monkeypatch.setattr(
        cloud_advisor,
        "poll_cloud_advisor_job",
        lambda *_a, **_kw: {"status": "ready", "balance_credits": 1842, "response": {}},
    )
    r_poll = client.get("/api/workbench/advisor/cloud/jobs/tok_paid_result")
    assert r_poll.status_code == 200
    assert r_poll.json()["status"] == "ready"


def test_v166_resolve_live_tariffs_and_dynamic_daily_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """支持按阶段热调扣分单价，且非法值安全回退默认单价。"""
    # 本用例使用内存夹具校验动态单价与日上限逻辑，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    assert cloud_advisor.resolve_live_tariffs(None) == {"standard": 20, "expert": 50}
    assert cloud_advisor.resolve_live_tariffs({"tariff": {"standard": 10, "expert": 30}}) == {
        "standard": 10,
        "expert": 30,
    }
    assert cloud_advisor.resolve_live_tariffs({"tariff": {"standard": -5, "expert": True}}) == {
        "standard": 20,
        "expert": 50,
    }

    cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id="t_1",
        cloud_enabled=True,
        cloud_base_url="https://advisor.example.com",
        instance_id="inst_1",
        principal_id="pr_1",
        allowed_roles=("boss",),
        per_user_daily_credit_cap=100,
    )
    # 若已用 70 分、当前阶段将专家单价热调为 25 分，应允许放行（70+25 <= 100）
    ok_low, code_low, _ = cloud_advisor.evaluate_cloud_advisor_eligibility(
        viewer=_boss_viewer(),
        authenticated_role="boss",
        lens_switched=False,
        cfg=cfg,
        mode="expert",
        daily_used=70,
        intent="overview",
        tariff_expert=25,
    )
    assert ok_low
    assert code_low == "ok"


def test_v166_frontend_js_wechat_x5_anti_loop_and_dynamic_tariffs_in_node() -> None:
    """Node 沙盒验证：版本头上报、X5 最多刷 2 次、保留 query/hash、清理 URL 与动态单价。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("本机未安装 node，跳过前端运行时测试")

    for fname in ("api.js", "ai_advisor.js"):
        chk = subprocess.run(
            [node, "--check", str(_STATIC_COCKPIT / fname)],
            capture_output=True,
            text=True,
        )
        assert chk.returncode == 0, f"{fname} 语法错误:\n{chk.stderr}"

    script = r"""
    const fs = require('fs');
    const vm = require('vm');
    const apiSrc = fs.readFileSync(process.env.API_JS, 'utf8');
    const advSrc = fs.readFileSync(process.env.ADV_JS, 'utf8');

    function runApiScenario(opts) {
      const replaced = [];
      const historyReplaced = [];
      const appended = [];
      const fetchCalls = [];
      let composerVal = opts.composerVal || '';

      function makeEl(tag) {
        return {
          tagName: String(tag || 'DIV').toUpperCase(),
          id: '',
          className: '',
          textContent: '',
          type: '',
          style: {},
          children: [],
          attributes: {},
          parentNode: null,
          appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
          removeChild(c) { this.children = this.children.filter((x) => x !== c); },
          setAttribute(k, v) { this.attributes[k] = String(v); },
          addEventListener() {},
        };
      }
      const body = makeEl('body');
      const sandbox = {
        URL,
        URLSearchParams,
        Promise,
        setTimeout,
        clearTimeout,
        console,
        __SMB_OFFLINE_STANDALONE__: Boolean(opts.offline),
        window: null,
        location: {
          href: opts.href,
          search: new URL(opts.href).search,
          pathname: new URL(opts.href).pathname,
          hash: new URL(opts.href).hash,
          replace(u) { replaced.push(u); },
          reload() { replaced.push('RELOAD'); },
        },
        history: {
          replaceState(_s, _t, u) { historyReplaced.push(u); },
        },
        document: {
          body,
          querySelector(sel) {
            if (sel === 'meta[name="smb-cockpit-build"]' && opts.build) {
              return { getAttribute: () => opts.build };
            }
            return null;
          },
          getElementById(id) {
            if (id === 'zk-advisor-input') return { value: composerVal };
            return body.children.find((c) => c.id === id) || null;
          },
          createElement: makeEl,
        },
        fetch(url, init) {
          fetchCalls.push({ url, headers: init.headers });
          return Promise.resolve({
            ok: opts.status >= 200 && opts.status < 300,
            status: opts.status,
            headers: {
              get(k) {
                const map = opts.respHeaders || {};
                return map[String(k).toLowerCase()] || null;
              },
            },
            json() { return Promise.resolve(opts.respBody || {}); },
          });
        },
      };
      sandbox.window = sandbox;
      vm.runInNewContext(apiSrc, sandbox);
      return { sandbox, replaced, historyReplaced, body, fetchCalls };
    }

    (async () => {
      // 场景 1：首次遇到 409 保留原有 query 与 hash，递增 _r=1
      const s1 = runApiScenario({
        build: 'oldbuild1111',
        href: 'http://127.0.0.1:8000/cockpit?tab=alerts&preset=30d#sec1',
        status: 409,
        respHeaders: { 'x-cockpit-build-expected': 'newbuild2222' },
        respBody: {
          detail: {
            code: 'client_assets_stale',
            expected_build: 'newbuild2222',
            message: '请刷新',
          },
        },
      });
      let threw409 = false;
      try {
        await s1.sandbox.SMBAPI.post('/api/workbench/advisor/cloud/redeem', { topup_code: 'X' });
      } catch (e) {
        threw409 = e.status === 409 && e.code === 'client_assets_stale';
      }
      if (!threw409) throw new Error('场景1 未抛出 409 client_assets_stale');
      if (s1.fetchCalls[0].headers['X-Cockpit-Build'] !== 'oldbuild1111') {
        throw new Error('场景1 未上报 X-Cockpit-Build');
      }
      if (s1.replaced.length !== 1) throw new Error('场景1 应触发 1 次 location.replace');
      const u1 = new URL(s1.replaced[0]);
      const keepOk =
        u1.searchParams.get('tab') === 'alerts' &&
        u1.searchParams.get('preset') === '30d' &&
        u1.hash === '#sec1';
      if (!keepOk) {
        throw new Error('场景1 丢失了原始 query 或 hash: ' + s1.replaced[0]);
      }
      if (u1.searchParams.get('_b') !== 'newbuild2222' || u1.searchParams.get('_r') !== '1') {
        throw new Error('场景1 未正确写入 _b/_r: ' + s1.replaced[0]);
      }

      // 场景 2：微信 X5 已自动刷 2 次（_r=2）必须停止刷新改弹手动引导，严禁死循环
      const s2 = runApiScenario({
        build: 'oldbuild1111',
        href: 'http://127.0.0.1:8000/cockpit?_b=newbuild2222&_r=2',
        status: 409,
        respBody: {
          detail: {
            code: 'client_assets_stale',
            expected_build: 'newbuild2222',
            message: '请刷新',
          },
        },
      });
      try {
        await s2.sandbox.SMBAPI.post('/api/workbench/advisor/cloud/redeem', { topup_code: 'X' });
      } catch (_e) {}
      if (s2.replaced.length !== 0) throw new Error('场景2 _r=2 仍继续自动刷新（死循环风险）');
      if (!s2.body.children.some((c) => c.id === 'smb-stale-assets-banner')) {
        throw new Error('场景2 未展示手动刷新引导条');
      }

      // 场景 3：输入框有未发送内容时暂停自动刷新，改为温和提示条
      const s3 = runApiScenario({
        build: 'oldbuild1111',
        href: 'http://127.0.0.1:8000/cockpit',
        composerVal: '正在打一半的问题',
        status: 200,
        respHeaders: { 'x-cockpit-assets-stale': '1', 'x-cockpit-build-expected': 'newbuild2222' },
        respBody: { ok: true },
      });
      await s3.sandbox.SMBAPI.get('/api/workbench/advisor/cloud/status');
      if (s3.replaced.length !== 0) throw new Error('场景3 存在未发送输入却直接强刷丢文本');
      if (!s3.body.children.some((c) => c.id === 'smb-stale-assets-banner')) {
        throw new Error('场景3 未弹出防丢文本提示条');
      }

      // 场景 4：版本匹配加载成功后自动用 history.replaceState 清理 _b/_r
      const s4 = runApiScenario({
        build: 'newbuild2222',
        href: 'http://127.0.0.1:8000/cockpit?tab=alerts&_b=newbuild2222&_r=1#top',
        status: 200,
        respBody: { ok: true },
      });
      if (s4.historyReplaced.length !== 1 || s4.historyReplaced[0] !== '/cockpit?tab=alerts#top') {
        throw new Error('场景4 未正确清理 _b/_r: ' + JSON.stringify(s4.historyReplaced));
      }

      // 场景 5：离线独立演示页绝不上报 X-Cockpit-Build 也不自动刷新
      const s5 = runApiScenario({
        build: 'oldbuild1111',
        offline: true,
        href: 'file:///tmp/demo.html',
        status: 200,
        respHeaders: { 'x-cockpit-assets-stale': '1' },
        respBody: { ok: true },
      });
      await s5.sandbox.SMBAPI.get('/api/workbench/overview');
      if (s5.fetchCalls[0].headers['X-Cockpit-Build']) {
        throw new Error('场景5 离线页不应发送版本头');
      }
      if (s5.replaced.length !== 0) throw new Error('场景5 离线页不应触发刷新');

      // 场景 6：ai_advisor.js 动态渲染服务端下发的可调单价（12分 / 38分），无硬编码 50/20
      const nodes = [];
      function mk(tag) {
        const n = {
          tagName: String(tag || 'DIV').toUpperCase(),
          id: '',
          className: '',
          textContent: '',
          value: '',
          type: '',
          title: '',
          style: {},
          children: [],
          attributes: {},
          classList: {
            _s: new Set(),
            add(c) { this._s.add(c); },
            remove(c) { this._s.delete(c); },
            toggle(c, f) { if (f) this._s.add(c); else this._s.delete(c); },
            contains(c) { return this._s.has(c); },
          },
          appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
          replaceChildren(...a) { this.children = []; a.forEach((x) => this.appendChild(x)); },
          setAttribute(k, v) { this.attributes[k] = String(v); },
          getAttribute(k) { return this.attributes[k] || null; },
          addEventListener() {},
          focus() {},
        };
        nodes.push(n);
        return n;
      }
      const advBody = mk('body');
      const advSandbox = {
        URLSearchParams,
        Promise,
        setTimeout,
        clearTimeout,
        console,
        window: null,
        SMBAPI: {
          get: async (p) => {
            if (p === '/api/workbench/advisor/cloud/status') {
              return {
                activated: true,
                cloud_enabled: true,
                byok_enabled: false,
                tariffs: { standard: 12, expert: 38 },
                wallet: { balance_credits: 1880, tariff: { standard: 12, expert: 38 } },
              };
            }
            return {};
          },
          post: async () => ({}),
        },
        document: {
          readyState: 'complete',
          documentElement: { getAttribute: () => 'light' },
          body: advBody,
          createElement: mk,
          getElementById: (id) => nodes.find((n) => n.id === id) || null,
          querySelectorAll: () => [],
          addEventListener() {},
        },
      };
      advSandbox.window = advSandbox;
      vm.runInNewContext(advSrc, advSandbox);
      advSandbox.SMBAIAdvisor.init({ getRole: () => 'boss', isDemo: () => false });
      advSandbox.SMBAIAdvisor.open();
      await new Promise((r) => setTimeout(r, 20));
      const allTexts = [];
      (function walk(n) {
        if (n.textContent) allTexts.push(n.textContent);
        (n.children || []).forEach(walk);
      })(advBody);
      // v1.7.2：隐藏对话逐次积分数字，仅展示「智能匹配 / 专家团 / 资深专家 / 本机直查」
      const hasTiers =
        allTexts.includes('专家团') &&
        allTexts.includes('资深专家') &&
        allTexts.includes('智能匹配');
      if (!hasTiers) {
        throw new Error('场景6 未渲染专家档位标签，实际文本: ' + JSON.stringify(allTexts));
      }
      if (allTexts.some((t) => /\d+分/.test(t))) {
        throw new Error('场景6 模式条仍暴露逐次积分数字: ' + JSON.stringify(allTexts));
      }
      console.log('ALL_6_JS_SCENARIOS_OK');
    })().catch((e) => { console.error(e); process.exit(1); });
    """
    res = subprocess.run(
        [node, "-e", script],
        env={
            "PATH": str(Path(node).parent),
            "API_JS": str(_STATIC_COCKPIT / "api.js"),
            "ADV_JS": str(_STATIC_COCKPIT / "ai_advisor.js"),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        },
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Node 前端运行时回归失败:\n{res.stdout}\n{res.stderr}"
    assert "ALL_6_JS_SCENARIOS_OK" in res.stdout
