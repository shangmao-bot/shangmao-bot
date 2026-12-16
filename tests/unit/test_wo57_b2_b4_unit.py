"""WO-57 批次 B2 + B4 单元测试（零 DB 依赖，覆盖 Python 语义/安全 + Node.js 真实前端交互）。

覆盖：
- B2.1（Q09 / 12-15 #2）：纯假设算术与显式「不查真实账本」隔离（Decimal、零扣费、sales 隔离）；
- B2.3（Q02 / 12-15 #4）：公式/口径/来源追问 600s 多轮时间窗继承；
- B2.4（Q06）& B2.5（Q11）：毛利+费用/退货联合意图路由、销售目标进度意图路由；
- B4.1（12-15 #2/#8, GPT §4.4/§5.1）：真实 ai_advisor.js 在 Node.js 下验证一问一卡、
  切视角隔离/恢复、同坐标系滚动定位与移动端 drawer_mcp 兜底；
- B4.2 & Z-P2-08：渠道清单状态诊断、环境回退、验签 URL 复验、注入 client 不绕过私网拦截；
- Z-P2-05：企微 AES-256-CBC 回调解密（XML/JSON + corp_id 严验 + XXE 拦截）；
- Z-P2-06：What-If 沙盘 100% 缺成本归类为 locked_missing_cost。
"""

from __future__ import annotations

import base64
import json
import os
import struct
import subprocess
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from shangmao.api import advisor_router, ai_advisor, cloud_advisor
from shangmao.im.wecom_app import WeComAppAdapter, decrypt_wecom_callback
from shangmao.sandbox_whatif.engine import WhatIfLevers, run_whatif_simulation_pure

_REPO_ROOT = Path(__file__).resolve().parents[2]
_AI_ADVISOR_JS = _REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit" / "ai_advisor.js"


def _sign_manifest(payload: dict[str, Any], priv: Ed25519PrivateKey) -> tuple[str, dict[str, str]]:
    canonical = cloud_advisor.canonical_json_bytes(payload)
    sig_b64 = base64.b64encode(priv.sign(canonical)).decode("ascii")
    pub_raw = priv.public_key().public_bytes_raw()
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    return sig_b64, {str(payload["key_id"]): pub_b64}


def _encrypt_wecom(raw_msg: str, *, aes_key_b64_43: str, corp_id: str) -> str:
    aes_key = base64.b64decode(aes_key_b64_43 + "=")
    msg_b = raw_msg.encode("utf-8")
    corp_b = corp_id.encode("utf-8")
    plain = b"0123456789abcdef" + struct.pack("!I", len(msg_b)) + msg_b + corp_b
    pad_len = 32 - (len(plain) % 32)
    padded = plain + bytes([pad_len]) * pad_len
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(aes_key[:16]))
    enc = cipher.encryptor()
    return base64.b64encode(enc.update(padded) + enc.finalize()).decode("ascii")


def test_b2_fictional_no_ledger_arithmetic_and_routing() -> None:
    """B2.1：纯假设算术与虚构不查账题精确识别、高精度算账、零外部路由、隔离 sales 权限。"""
    q_arith = (
        "这是纯假设题，不要查真实账本：假设进价 35 元、卖价 48 元、卖 100 箱，毛利和毛利率是多少？"
    )
    assert advisor_router.is_fictional_no_ledger_request(q_arith) is True
    assert (
        advisor_router.is_fictional_no_ledger_request(
            "虚构一个新品推广案例，不用查公司账本，帮我复盘怎么推"
        )
        is True
    )
    assert advisor_router.is_fictional_no_ledger_request("这个月销售额和毛利是多少？") is False

    rt = advisor_router.route_advisor_message(
        q_arith, intent="overview", explicit_channel="cloud_expert"
    )
    assert rt.decision == "local_free"
    assert rt.reason == "fictional_no_ledger"
    assert rt.forbid_remote is True
    assert rt.forbid_paid is True

    res = ai_advisor.build_fictional_no_ledger_response(q_arith, "boss")
    assert res.route_decision == "local_free"
    assert res.engine_mode == "deterministic"
    assert "未查询公司真实账本" in res.reply
    assert "¥13.00" in res.reply
    assert "27.08%" in res.reply
    assert "¥4,800.00" in res.reply
    assert "¥3,500.00" in res.reply
    assert "¥1,300.00" in res.reply

    # sales 角色问纯假设成本毛利题不泄露任何敏感财务词且不查账
    res_sales = ai_advisor.build_fictional_no_ledger_response(q_arith, "sales")
    assert res_sales.engine_mode == "permission_denied"
    assert "未查询公司真实账本" in res_sales.reply
    assert "毛利率" not in res_sales.reply
    assert "¥13.00" not in res_sales.reply

    # 虚构推广/复盘题（无算术参数）返回非账本推演框架，零真实报表覆盖
    res_promo = ai_advisor.build_fictional_no_ledger_response(
        "虚构一个新品推广场景，别查真实账本，给个推广推演思路", "boss"
    )
    assert res_promo.route_decision == "local_free"
    assert "未查询公司真实账本" in res_promo.reply
    assert not res_promo.metrics


def test_b2_caliber_followup_margin_fee_and_target_intents() -> None:
    """B2.3/B2.4/B2.5：口径追问继承、毛利+费用/退货联合路由、销售目标意图路由。"""
    # Q02：22 字口径追问在 600s 内稳定继承上轮 overview 作用域
    turn = advisor_router.preprocess_advisor_turn(
        "销售总额、销退、净额是怎么算的，数据从哪来？",
        prev_intent="overview",
        prev_turn_age_seconds=45.0,
    )
    assert turn.inherited_context is True
    assert turn.effective_intent == "overview"

    # Q06：同时提及毛利与费用/退货时，优先走 margin_waterfall 而非被 expenses 抢走
    assert (
        ai_advisor.classify_advisor_intent("这个月毛利为什么偏低，费用和退货影响大不大？")
        == "margin_waterfall"
    )
    # 纯费用/返利问题仍稳定走 expenses
    assert (
        ai_advisor.classify_advisor_intent("12月的厂家返利进度如何，实际收到多少钱？") == "expenses"
    )
    # Q11：销售目标达成进度走 target_progress
    assert (
        ai_advisor.classify_advisor_intent("这个月销售目标达成了多少，还差多少？")
        == "target_progress"
    )


def test_b4_activation_diagnostics_and_allowlist_hardening(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """B4.2 & Z-P2-08：清单诊断分类、环境回退、验签 URL 复验、注入 client 不绕过私网拦截。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.delenv("SMB_ADVISOR_MANIFEST_URL", raising=False)
    monkeypatch.delenv("SMB_ADVISOR_CLOUD_BASE_URL", raising=False)
    monkeypatch.delenv("SMB_ADVISOR_ALLOWED_HOSTS", raising=False)

    # 1. 未配置清单与环境地址 -> unconfigured
    p_unconf = cloud_advisor.load_advisor_channel_promo(config_dir=tmp_path)
    assert p_unconf["verified"] is False
    assert p_unconf["manifest_status"] == "unconfigured"
    assert p_unconf["cloud_base_url"] == ""
    assert "未预置" in p_unconf["manifest_hint"]

    # 2. 仅配置合法 HTTPS SMB_ADVISOR_CLOUD_BASE_URL -> env_base_configured
    monkeypatch.setenv("SMB_ADVISOR_CLOUD_BASE_URL", "https://advisor.example.com")
    p_env = cloud_advisor.load_advisor_channel_promo(config_dir=tmp_path)
    assert p_env["manifest_status"] == "env_base_configured"
    assert p_env["cloud_base_url"] == "https://advisor.example.com"
    monkeypatch.delenv("SMB_ADVISOR_CLOUD_BASE_URL", raising=False)

    # 3. 零出网模式 -> zero_egress_locked
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    p_zero = cloud_advisor.load_advisor_channel_promo(config_dir=tmp_path)
    assert p_zero["manifest_status"] == "zero_egress_locked"
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    # 4. Z-P2-08：即使注入 MockTransport，https://127.0.0.1 仍被结构性拦截（0 次出网请求）
    local_hits: list[str] = []

    def _trap_handler(req: httpx.Request) -> httpx.Response:
        local_hits.append(str(req.url))
        return httpx.Response(200, json={})

    p_loop = cloud_advisor.load_advisor_channel_promo(
        manifest_url="https://127.0.0.1/advisor-channel-manifest.json",
        http_client=httpx.Client(transport=httpx.MockTransport(_trap_handler)),
        config_dir=tmp_path,
    )
    assert local_hits == []
    assert p_loop["manifest_status"] == "manifest_url_rejected"
    assert p_loop["manifest_error_code"] == "private_ip_blocked"

    # 5. Z-P2-08：验签通过但 manifest.cloud_base_url 不在 SMB_ADVISOR_ALLOWED_HOSTS 内 -> 拒绝
    priv = Ed25519PrivateKey.generate()
    now_iso = datetime.now(UTC).isoformat()
    exp_iso = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    payload = {
        "schema_version": "1",
        "key_id": "test-k1",
        "published_at": now_iso,
        "cloud_base_url": "https://evil.example.org",
        "wechat_display_name": "官方顾问",
        "wechat_qr_text": "",
        "promo_headline": "测试",
        "promo_subtext": "测试",
        "initial_free_credits": 2000,
        "expires_at": exp_iso,
    }
    sig_b64, pubkeys = _sign_manifest(payload, priv)
    monkeypatch.setenv("SMB_ADVISOR_ALLOWED_HOSTS", "trusted.example.com")
    with pytest.raises(cloud_advisor.CloudAdvisorError) as ei:
        cloud_advisor.parse_and_verify_channel_manifest(payload, sig_b64, extra_pubkeys=pubkeys)
    assert ei.value.code == "host_not_allowed"

    # 6. 过期清单 -> manifest_expired
    expired_payload = {
        **payload,
        "cloud_base_url": "https://trusted.example.com",
        "expires_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
    }
    sig_exp, pk_exp = _sign_manifest(expired_payload, priv)
    cli_exp = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                text=(sig_exp if str(r.url).endswith(".sig") else json.dumps(expired_payload)),
            )
        )
    )
    p_exp = cloud_advisor.load_advisor_channel_promo(
        manifest_url="https://trusted.example.com/advisor-channel-manifest.json",
        http_client=cli_exp,
        extra_pubkeys=pk_exp,
        config_dir=tmp_path,
    )
    assert p_exp["manifest_status"] == "manifest_expired"

    # 7. 运行环境默认官方渠道清单预置 + runtime.env 白名单（12-15 #1 根治）
    from shangmao.instance_env import ALLOWED_RUNTIME_ENV_KEYS

    assert "SMB_ADVISOR_MANIFEST_URL" in ALLOWED_RUNTIME_ENV_KEYS
    assert "SMB_ADVISOR_CLOUD_BASE_URL" in ALLOWED_RUNTIME_ENV_KEYS
    assert "SMB_ADVISOR_ALLOWED_HOSTS" in ALLOWED_RUNTIME_ENV_KEYS
    # 测试环境默认不外联
    assert cloud_advisor._resolve_effective_manifest_url(None) == ""
    # 模拟真实生产运行态：未配置时自动解析到官方签名渠道清单；显式置空或已配环境基址时不覆盖
    monkeypatch.setattr(cloud_advisor, "_is_test_runtime", lambda: False)
    assert (
        cloud_advisor._resolve_effective_manifest_url(None)
        == cloud_advisor.OFFICIAL_ADVISOR_MANIFEST_URL
    )
    assert cloud_advisor._resolve_effective_manifest_url(None, has_env_base=True) == ""
    monkeypatch.setenv("SMB_ADVISOR_MANIFEST_URL", "")
    assert cloud_advisor._resolve_effective_manifest_url(None) == ""
    monkeypatch.delenv("SMB_ADVISOR_MANIFEST_URL", raising=False)
    cloud_advisor.reset_channel_promo_cache()


def test_b4_wecom_aes_decrypt_and_whatif_missing_cost_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Z-P2-05 企微 AES 解密/corp_id 校验/XXE 拦截 + Z-P2-06 What-If 状态准确分类。"""
    aes_key_43 = base64.b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    assert len(aes_key_43) == 43

    xml_plain = (
        "<xml><MsgId>M-9001</MsgId><FromUserName>wx_rep_1</FromUserName>"
        "<Content>今日拜访万家超市</Content></xml>"
    )
    enc_xml = _encrypt_wecom(xml_plain, aes_key_b64_43=aes_key_43, corp_id="corp-alpha")
    out_xml = decrypt_wecom_callback(enc_xml, encoding_aes_key=aes_key_43, corp_id="corp-alpha")
    assert out_xml == {
        "msg_id": "M-9001",
        "from_user": "wx_rep_1",
        "text": "今日拜访万家超市",
        "corp_id": "corp-alpha",
    }

    # corp_id 不匹配拒收
    with pytest.raises(ValueError, match="corp_id"):
        decrypt_wecom_callback(enc_xml, encoding_aes_key=aes_key_43, corp_id="corp-other")

    # 含 DOCTYPE 的 XXE XML 拒收
    xxe_enc = _encrypt_wecom(
        "<!DOCTYPE x><xml><MsgId>1</MsgId></xml>",
        aes_key_b64_43=aes_key_43,
        corp_id="corp-alpha",
    )
    with pytest.raises(ValueError, match="禁止声明"):
        decrypt_wecom_callback(xxe_enc, encoding_aes_key=aes_key_43, corp_id="corp-alpha")

    # 适配器未配置环境变量时返回 None（fail-closed）；配置后自动解密
    adapter = WeComAppAdapter()
    monkeypatch.delenv("SMB_WECOM_ENCODING_AES_KEY", raising=False)
    monkeypatch.delenv("SMB_WECOM_CORP_ID", raising=False)
    assert adapter.decode_from_env(enc_xml) is None
    monkeypatch.setenv("SMB_WECOM_ENCODING_AES_KEY", aes_key_43)
    monkeypatch.setenv("SMB_WECOM_CORP_ID", "corp-alpha")
    assert adapter.decode_from_env(enc_xml) == out_xml

    # Z-P2-06：100% 缺成本 -> locked_missing_cost；零缺失且净成本<=0 -> locked_empty_period
    rep_miss = run_whatif_simulation_pure(
        tenant_id="t-unit",
        period="2026-11",
        baseline_sales_cents=0,
        baseline_cost_cents=0,
        levers=WhatIfLevers(),
        missing_cost_line_count=2,
        missing_cost_sales_ratio=Decimal("1.0000"),
    )
    assert rep_miss.computable is False
    assert rep_miss.status == "locked_missing_cost"

    rep_empty = run_whatif_simulation_pure(
        tenant_id="t-unit",
        period="2026-11",
        baseline_sales_cents=10000,
        baseline_cost_cents=0,
        levers=WhatIfLevers(),
        missing_cost_line_count=0,
        missing_cost_sales_ratio=Decimal("0"),
    )
    assert rep_empty.computable is False
    assert rep_empty.status == "locked_empty_period"


def test_b4_ai_advisor_ui_single_card_lens_history_scroll_and_mobile_mcp() -> None:
    """B4.1 & Z-P2-04：在 Node.js DOM 中验证一问一卡、切视角保留隔离、滚动与移动 MCP。"""
    js_path_json = json.dumps(str(_AI_ADVISOR_JS))
    script = (
        "const fs = require('fs');\n"
        "const vm = require('vm');\n"
        "class FakeClassList {\n"
        "  constructor(el) { this.el = el; this.set = new Set(); }\n"
        "  _sync() { this.el._className = Array.from(this.set).join(' '); }\n"
        "  add(...cs) { cs.forEach((c) => c && this.set.add(c)); this._sync(); }\n"
        "  remove(...cs) { cs.forEach((c) => this.set.delete(c)); this._sync(); }\n"
        "  toggle(c, force) {\n"
        "    if (force === undefined) {\n"
        "      if (this.set.has(c)) this.set.delete(c); else this.set.add(c);\n"
        "    } else if (force) this.set.add(c); else this.set.delete(c);\n"
        "    this._sync();\n"
        "  }\n"
        "  contains(c) { return this.set.has(c); }\n"
        "}\n"
        "const idMap = new Map();\n"
        "class FakeEl {\n"
        "  constructor(tag) {\n"
        "    this.tagName = String(tag || 'div').toUpperCase();\n"
        "    this._className = '';\n"
        "    this.classList = new FakeClassList(this);\n"
        "    this.children = []; this.parentNode = null;\n"
        "    this.attributes = {}; this.listeners = {}; this.style = {};\n"
        "    this.textContent = ''; this.value = '';\n"
        "    this.disabled = false; this.checked = false;\n"
        "    this.scrollTop = 0; this.scrollHeight = 1000;\n"
        "    this.clientHeight = 400; this.offsetHeight = 100;\n"
        "    this.offsetTop = 0; this.offsetParent = null; this.isConnected = true;\n"
        "  }\n"
        "  get id() { return this.attributes.id || ''; }\n"
        "  set id(v) { this.attributes.id = String(v); idMap.set(String(v), this); }\n"
        "  get className() { return this._className; }\n"
        "  set className(v) {\n"
        "    this._className = String(v || '');\n"
        "    this.classList.set = new Set(this._className.split(/\\s+/).filter(Boolean));\n"
        "  }\n"
        "  get firstChild() { return this.children[0] || null; }\n"
        "  appendChild(c) {\n"
        "    if (!c) return c;\n"
        "    c.parentNode = this;\n"
        "    if (this.id === 'zk-advisor-msgs') c.offsetParent = this;\n"
        "    this.children.push(c); return c;\n"
        "  }\n"
        "  removeChild(c) {\n"
        "    const idx = this.children.indexOf(c);\n"
        "    if (idx >= 0) this.children.splice(idx, 1);\n"
        "    c.parentNode = null; return c;\n"
        "  }\n"
        "  remove() { if (this.parentNode) this.parentNode.removeChild(this); }\n"
        "  replaceChildren(...nodes) {\n"
        "    this.children.forEach((c) => { c.parentNode = null; });\n"
        "    this.children = [];\n"
        "    nodes.forEach((n) => this.appendChild(n));\n"
        "  }\n"
        "  setAttribute(k, v) {\n"
        "    this.attributes[k] = String(v);\n"
        "    if (k === 'id') idMap.set(String(v), this);\n"
        "  }\n"
        "  getAttribute(k) {\n"
        "    return Object.prototype.hasOwnProperty.call(this.attributes, k)\n"
        "      ? this.attributes[k] : null;\n"
        "  }\n"
        "  addEventListener(ev, fn) {\n"
        "    (this.listeners[ev] = this.listeners[ev] || []).push(fn);\n"
        "  }\n"
        "  click() {\n"
        "    if (this.disabled) return;\n"
        "    (this.listeners.click || []).forEach((fn) => fn({ preventDefault() {} }));\n"
        "  }\n"
        "  focus() {}\n"
        "}\n"
        "function findAll(root, pred, out = []) {\n"
        "  if (!root) return out;\n"
        "  if (pred(root)) out.push(root);\n"
        "  (root.children || []).forEach((c) => findAll(c, pred, out));\n"
        "  return out;\n"
        "}\n"
        "function collectText(el) {\n"
        "  if (!el) return '';\n"
        "  let s = el.textContent || '';\n"
        "  (el.children || []).forEach((c) => { s += ' ' + collectText(c); });\n"
        "  return s;\n"
        "}\n"
        "const bodyEl = new FakeEl('body');\n"
        "let mcpGuideOpened = 0;\n"
        "const qScope = {\n"
        "  period_start: '2026-12-01', period_end: '2026-12-16', as_of_date: '2026-12-15',\n"
        "};\n"
        "const sandbox = {\n"
        "  console, Date, Math, JSON, Map, Set, Promise, Number, String, Boolean,\n"
        "  Array, Object, RegExp, URLSearchParams, encodeURIComponent,\n"
        "  setTimeout: (fn) => { fn(); return 1; },\n"
        "  clearTimeout: () => {},\n"
        "  document: {\n"
        "    body: bodyEl, documentElement: new FakeEl('html'), readyState: 'complete',\n"
        "    createElement: (t) => new FakeEl(t),\n"
        "    getElementById: (id) => idMap.get(id) || null,\n"
        "    addEventListener: () => {}, querySelectorAll: () => [],\n"
        "  },\n"
        "  location: { pathname: '/m', assign: () => {}, reload: () => {} },\n"
        "  SMBAPI: {\n"
        "    withDemo: (u) => u,\n"
        "    get: async (url) => {\n"
        "      if (url.includes('/cloud/status')) {\n"
        "        return {\n"
        "          activated: true, cloud_enabled: true, eligible_for_cloud: true,\n"
        "          can_manage: true, wallet: { balance_credits: 500 },\n"
        "          billing_policy: { standard: 20, expert: 50, economy: 5, config_version: 1 },\n"
        "        };\n"
        "      }\n"
        "      if (url.includes('/jobs-recent')) return { items: [] };\n"
        "      return {};\n"
        "    },\n"
        "    post: async (_url, payload) => {\n"
        "      if (payload.trigger_source === 'user_confirmed') {\n"
        "        return {\n"
        "          intent: 'overview', intent_label: '专家团会诊',\n"
        "          engine_mode: 'cloud_expert_verified', cloud_actual_tier: 'expert',\n"
        "          reply: '专家团最终深度诊断结论', metrics: [], bullets: ['核心建议一'],\n"
        "          doc_refs: [], actions: [], suggestions: [], disclosure: '专家团核验完成',\n"
        "          query_scope: qScope,\n"
        "        };\n"
        "      }\n"
        "      if (payload.message === '需要确认升级的复杂问题') {\n"
        "        return {\n"
        "          intent: 'overview', intent_label: '经营诊断',\n"
        "          engine_mode: 'deterministic', reply: '本机初诊金额 ¥12,000.00',\n"
        "          metrics: [], bullets: [], doc_refs: [], actions: [], suggestions: [],\n"
        "          disclosure: '本机直查', query_scope: qScope,\n"
        "          cloud_cta: {\n"
        "            kind: 'confirm_cloud_diagnosis', message: '可升级专家团深度分析',\n"
        "            expert_confirm_token: 'tok_exp_1', confirm_message_id: 'mid_1',\n"
        "            original_message: '需要确认升级的复杂问题', expected_config_version: 1,\n"
        "          },\n"
        "        };\n"
        "      }\n"
        "      const lt = payload.role_lens || 'boss';\n"
        "      return {\n"
        "        intent: 'overview', intent_label: '经营全貌', engine_mode: 'deterministic',\n"
        "        reply: `视角[${lt}]专属回复：${payload.message}`,\n"
        "        metrics: [], bullets: [], doc_refs: [], suggestions: [],\n"
        "        actions: [{ label: '连接电脑 AI 助手', kind: 'drawer_mcp', target: 'mcp' }],\n"
        "        disclosure: '本机直查', query_scope: qScope,\n"
        "      };\n"
        "    },\n"
        "  },\n"
        "};\n"
        "sandbox.window = sandbox;\n"
        f"vm.runInNewContext(fs.readFileSync({js_path_json}, 'utf8'), sandbox);\n"
        "(async () => {\n"
        "  const flush = () => new Promise((r) => setImmediate(r));\n"
        "  sandbox.SMBAIAdvisor.init({\n"
        "    getRole: () => 'boss', isDemo: () => false, getFilters: () => ({}),\n"
        "    openMcpGuide: () => { mcpGuideOpened += 1; },\n"
        "  });\n"
        "  sandbox.SMBAIAdvisor.open();\n"
        "  await flush();\n"
        "  await sandbox.SMBAIAdvisor.ask('需要确认升级的复杂问题', '');\n"
        "  await flush();\n"
        "  const msgList = idMap.get('zk-advisor-msgs');\n"
        "  const cBtns = findAll(\n"
        "    msgList, (e) => e.getAttribute('data-confirm-tier') === 'expert'\n"
        "  );\n"
        "  cBtns[0].click();\n"
        "  await flush();\n"
        "  const botCards = findAll(\n"
        "    msgList,\n"
        "    (e) => e.className.includes('zk-msg-bot') && !e.className.includes('welcome')\n"
        "  );\n"
        "  const cTxt = collectText(msgList);\n"
        "  const singleCardOk = botCards.length === 1 && cTxt.includes('专家团最终深度诊断结论')\n"
        "    && !cTxt.includes('已发起专家团会诊，稍候自动呈现');\n"
        "  msgList.offsetTop = 120; msgList.clientHeight = 400;\n"
        "  const origApp = msgList.appendChild.bind(msgList);\n"
        "  msgList.appendChild = (c) => {\n"
        "    origApp(c);\n"
        "    if (c && c.className && c.className.includes('zk-msg-bot')\n"
        "        && !c.className.includes('zk-msg-typing')) {\n"
        "      c.offsetHeight = 520; c.offsetTop = 600;\n"
        "    }\n"
        "    return c;\n"
        "  };\n"
        "  await sandbox.SMBAIAdvisor.ask('老板视角独有提问', '');\n"
        "  await flush();\n"
        "  const scrollTopMeasured = msgList.scrollTop;\n"
        "  msgList.appendChild = origApp;\n"
        "  const actBtns = findAll(\n"
        "    msgList,\n"
        "    (e) => e.className.includes('zk-act-btn') && collectText(e).includes('连接电脑')\n"
        "  );\n"
        "  if (actBtns.length) actBtns[0].click();\n"
        "  await flush();\n"
        "  const getLens = (id) => findAll(\n"
        "    bodyEl,\n"
        "    (e) => e.className.includes('zk-lens-btn') && e.getAttribute('data-lens') === id\n"
        "  )[0];\n"
        "  getLens('finance').click(); await flush();\n"
        "  const finTxt = collectText(msgList);\n"
        "  const finViewNoBossLeak = !finTxt.includes('老板视角独有提问')\n"
        "    && finTxt.includes('暂存');\n"
        "  await sandbox.SMBAIAdvisor.ask('财务视角独有提问', ''); await flush();\n"
        "  getLens('sales').click(); await flush();\n"
        "  const sTxt = collectText(msgList);\n"
        "  const salesIsolated = !sTxt.includes('老板视角独有提问')\n"
        "    && !sTxt.includes('财务视角独有提问');\n"
        "  getLens('boss').click(); await flush();\n"
        "  const bTxt = collectText(msgList);\n"
        "  const bossRestoredOk = bTxt.includes('老板视角独有提问')\n"
        "    && bTxt.includes('专家团最终深度诊断结论') && !bTxt.includes('财务视角独有提问');\n"
        "  sandbox.SMBAIAdvisor.beginLogout();\n"
        "  sandbox.SMBAIAdvisor.init({\n"
        "    getRole: () => 'boss', isDemo: () => false, getFilters: () => ({}),\n"
        "  });\n"
        "  sandbox.SMBAIAdvisor.open(); await flush();\n"
        "  const afterOut = collectText(idMap.get('zk-advisor-msgs'));\n"
        "  const clearedAfterLogout = !afterOut.includes('老板视角独有提问');\n"
        "  console.log(JSON.stringify({\n"
        "    singleCardOk, scrollTopMeasured, mcpGuideOpened,\n"
        "    finViewNoBossLeak, salesIsolated, bossRestoredOk, clearedAfterLogout,\n"
        "  }));\n"
        "})();\n"
    )
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"node failed:\nSTDERR: {proc.stderr}\nSTDOUT: {proc.stdout}"
    res = json.loads(proc.stdout.strip().splitlines()[-1])
    assert res["singleCardOk"] is True
    assert res["scrollTopMeasured"] == 590
    assert res["mcpGuideOpened"] == 1
    assert res["finViewNoBossLeak"] is True
    assert res["salesIsolated"] is True
    assert res["bossRestoredOk"] is True
    assert res["clearedAfterLogout"] is True
