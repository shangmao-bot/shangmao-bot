"""WO-61 单元测试：纯净 DeepSeek 对话 Harness（删除旧卡）与新经销专家会员 MCP（订阅制）。"""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from shangmao.api import advisor_harness as H
from shangmao.api import expert_membership_mcp as M
from shangmao.api.cloud_advisor import CloudAdvisorConfigRow, CloudAdvisorError
from shangmao.api.cockpit_schemas import (
    AdvisorAction,
    AdvisorChatHistoryItem,
    AdvisorChatResponse,
    AdvisorMetric,
    AdvisorSuggestion,
)
from shangmao.auth.viewer import ViewerContext
from shangmao.security.egress import EgressLockStatus
from shangmao.updater import trust as updater_trust

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
COCKPIT_STATIC = REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"
SH_TZ = ZoneInfo("Asia/Shanghai")
TID = "t_wo61_unit"


def _make_viewer(role: str = "boss") -> ViewerContext:
    return ViewerContext(
        tenant_id=TID,
        user_id=f"u_{role}",
        username=f"user_{role}",
        role=role,
        is_demo=False,
        auth_method="session",
    )


def _make_cfg(*, instance_id: str = "", activated_at: str = "") -> CloudAdvisorConfigRow:
    return CloudAdvisorConfigRow(
        tenant_id=TID,
        cloud_enabled=bool(instance_id),
        cloud_base_url="https://expert-mcp.example.com",
        instance_id=instance_id,
        principal_id="p_unit" if instance_id else "",
        activated_at=activated_at,
        consent_accepted_at=activated_at,
        privacy_tier="strict_signals",
        cloud_sensitive_signal_waiver=False,
        allowed_roles=("boss", "finance", "ops", "scm", "admin"),
        per_user_daily_credit_cap=0,
        admin_auto_expert_enabled=False,
        admin_auto_expert_daily_cap=0,
        byok_enabled=True,
        byok_provider="deepseek",
        byok_base_url="https://api.deepseek.com/v1",
        byok_model="deepseek-chat",
        byok_allow_local_ollama=False,
        byok_allow_freeform_ollama=False,
        byok_allow_loopback_under_zero_egress=False,
    )


def _make_signed_ticket(
    priv: Ed25519PrivateKey,
    key_id: str,
    *,
    expires_at: str,
    plan_label: str = "新经销快消专家智囊年度订阅会员",
    subscription_id: str = "sub_wo61_001",
    tenant_id: str | None = TID,
    instance_id: str | None = None,
    ticket_type: str = "subscription",
) -> str:
    payload_bytes = json.dumps(
        {
            "plan_label": plan_label,
            "subscription_id": subscription_id,
            "product_scope": "expert_membership_mcp",
            "not_before": "2026-01-01T00:00:00+08:00",
            "expires_at": expires_at,
            "tenant_id": tenant_id,
            "instance_id": instance_id,
            "ticket_type": ticket_type,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    sig_bytes = priv.sign(payload_bytes)
    p_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    s_b64 = base64.urlsafe_b64encode(sig_bytes).decode("ascii").rstrip("=")
    return f"zkm1.{key_id}.{p_b64}.{s_b64}"


def test_ed25519_membership_activation_expiry_toggle_and_private_perms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode("ascii")
    monkeypatch.setitem(
        updater_trust.OFFICIAL_TRUSTED_PUBKEYS,
        updater_trust.OFFICIAL_MEMBERSHIP_KEY_ID,
        pub_b64,
    )

    ticket = _make_signed_ticket(
        priv,
        updater_trust.OFFICIAL_MEMBERSHIP_KEY_ID,
        expires_at="2028-12-31T23:59:59+08:00",
    )

    # 1) 未勾选脱敏知情同意必须拦截
    with pytest.raises(CloudAdvisorError) as exc_consent:
        M.activate_or_renew_expert_membership(
            tenant_id=TID,
            actor_user_id="u_boss",
            subscription_code=ticket,
            mcp_base_url="",
            consent_accepted=False,
            config_dir=tmp_path,
        )
    assert exc_consent.value.code == "consent_required"

    # 2) 篡改签名必须 Fail-Closed 拒绝
    tampered = ticket[:-4] + ("AAAA" if not ticket.endswith("AAAA") else "BBBB")
    with pytest.raises(CloudAdvisorError) as exc_sig:
        M.activate_or_renew_expert_membership(
            tenant_id=TID,
            actor_user_id="u_boss",
            subscription_code=tampered,
            mcp_base_url="",
            consent_accepted=True,
            config_dir=tmp_path,
        )
    assert exc_sig.value.code in {"invalid_subscription_sig", "invalid_subscription_code"}

    # 3) 合法订阅码激活并落盘 0o600 私有文件
    view = M.activate_or_renew_expert_membership(
        tenant_id=TID,
        actor_user_id="u_boss",
        subscription_code=ticket,
        mcp_base_url="",
        consent_accepted=True,
        config_dir=tmp_path,
    )
    assert view.status == "active"
    assert view.mcp_mounted is True
    assert view.expires_date == "2028-12-31"
    assert len(view.tools) == 3

    sub_file = tmp_path / "byok" / f"{TID}_expert_membership.json"
    assert sub_file.exists()
    if os.name != "nt":
        assert stat.S_IMODE(os.lstat(sub_file).st_mode) == 0o600

    # 4) 暂停与恢复挂载保留有效期
    paused = M.set_expert_membership_enabled(
        tenant_id=TID,
        actor_user_id="u_boss",
        enabled=False,
        config_dir=tmp_path,
    )
    assert paused.status == "active" and paused.enabled is False and paused.mcp_mounted is False
    assert paused.expires_date == "2028-12-31"

    resumed = M.set_expert_membership_enabled(
        tenant_id=TID,
        actor_user_id="u_boss",
        enabled=True,
        config_dir=tmp_path,
    )
    assert resumed.status == "active" and resumed.mcp_mounted is True

    # 5) 超过到期日自动判为 expired 且不再挂载专家 MCP
    expired_view = M.resolve_expert_membership_view(
        tenant_id=TID,
        config_dir=tmp_path,
        now_dt=datetime(2029, 1, 2, 10, 0, 0, tzinfo=SH_TZ),
    )
    assert expired_view.status == "expired"
    assert expired_view.mcp_mounted is False
    assert expired_view.days_remaining == 0


def test_remote_membership_verify_legacy_requires_migration_and_zero_egress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    # 1) 旧实例不再自动获赠会员，必须另取显式签名迁移票
    legacy_cfg = _make_cfg(instance_id="inst_demo_001", activated_at="2026-12-08T10:00:00+08:00")
    compat_view = M.resolve_expert_membership_view(
        tenant_id=TID,
        cfg=legacy_cfg,
        config_dir=tmp_path,
        now_dt=datetime(2026, 12, 19, 12, 0, 0, tzinfo=SH_TZ),
    )
    assert compat_view.status == "inactive"
    assert compat_view.mcp_mounted is False
    assert compat_view.status_reason == "signed_migration_required"

    # 2) 在线订阅中心校验（MockTransport，零真实出网）
    seen_verify: list[dict[str, Any]] = []

    def _mock_verify(req: httpx.Request) -> httpx.Response:
        seen_verify.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "subscription_id": "sub_remote_88",
                "plan_label": "新经销企业年度专家会员",
                "expires_at": "2027-11-30T23:59:59+08:00",
            },
        )

    mock_cli = httpx.Client(transport=httpx.MockTransport(_mock_verify))
    monkeypatch.setattr(
        M,
        "_make_pinned_client",
        lambda base, **_kw: (mock_cli, base.rstrip("/"), False, False),
    )
    remote_view = M.activate_or_renew_expert_membership(
        tenant_id=TID,
        actor_user_id="u_boss",
        subscription_code="XJX-SUB-2026-ABCD-8899",
        mcp_base_url="https://expert-mcp.example.com",
        consent_accepted=True,
        config_dir=tmp_path,
    )
    assert seen_verify == [
        {"subscription_code": "XJX-SUB-2026-ABCD-8899", "client_mode": "membership_mcp_v1"}
    ]
    assert remote_view.status == "active" and remote_view.mcp_mounted is True
    assert remote_view.expires_date == "2027-11-30"

    # 3) SMB_ZERO_EGRESS 开启时立即禁用专家会员 MCP 并阻断激活
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    locked_view = M.resolve_expert_membership_view(tenant_id=TID, config_dir=tmp_path)
    assert locked_view.zero_egress_locked is True
    assert locked_view.mcp_mounted is False
    with pytest.raises(CloudAdvisorError) as exc_zero:
        M.activate_or_renew_expert_membership(
            tenant_id=TID,
            actor_user_id="u_boss",
            subscription_code="XJX-SUB-2026-ABCD-8899",
            mcp_base_url="https://expert-mcp.example.com",
            consent_accepted=True,
            config_dir=tmp_path,
        )
    assert exc_zero.value.code == "zero_egress_blocked"


def test_expert_mcp_zero_pii_sanitization_role_boundaries_and_calculators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    active_view = M.ExpertMembershipView(
        status="active",
        enabled=True,
        mcp_mounted=True,
        plan_label="新经销年度专家会员",
        subscription_id="sub_1",
        code_masked="XJX-****8899",
        mcp_base_url="",
        activated_at="2026-12-19T10:00:00+08:00",
        expires_at="2027-12-19T23:59:59+08:00",
        expires_date="2027-12-19",
        days_remaining=365,
        consent_accepted=True,
        zero_egress_locked=False,
        tools=list(M.EXPERT_MCP_CATALOG),
    )

    # 1) 疑似手机号或 ERP 单号混入参数时硬拦截
    for dirty_val in ("13812345678", "XSFH2612140148", "RET-TH2612070003"):
        with pytest.raises(ValueError, match="拦截"):
            M.sanitize_expert_mcp_arguments(
                "expert_mcp_channel_diagnosis",
                {"issue_scenario": dirty_val, "return_rate_pct": 23.0},
            )

    # 2) 未声明的客户名/地址字段被彻底剥离
    cleaned = M.sanitize_expert_mcp_arguments(
        "expert_mcp_channel_diagnosis",
        {
            "issue_scenario": "high_return_rate",
            "category_type": "beverage",
            "return_rate_pct": 23.0,
            "gross_margin_pct": -2.0,
            "top1_return_share_pct": 48.5,
            "customer_name": "兴隆批发商行",
            "address": "建设路88号",
        },
    )
    assert "customer_name" not in cleaned and "address" not in cleaned
    assert cleaned["return_rate_pct"] == 23.0 and cleaned["gross_margin_pct"] == -2.0

    # 3) 三大专家 MCP 工具执行与角色隔离
    diag = M.execute_expert_membership_mcp_tool(
        viewer=_make_viewer("boss"),
        membership=active_view,
        tool_name="expert_mcp_channel_diagnosis",
        raw_args=cleaned,
        config_dir=tmp_path,
    )
    assert any("倒挂" in f for f in diag["expert_findings"])
    assert any("23.0%" in f for f in diag["expert_findings"])

    be_pos = M.execute_expert_membership_mcp_tool(
        viewer=_make_viewer("finance"),
        membership=active_view,
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args={
            "gross_margin_pct": 12.0,
            "scenario_input": {
                "visit_delivery_cost_yuan": 45.0,
                "monthly_visits": 4,
                "old_sku_monthly_gross_profit": 120.0,
                "new_sku_unit_gross_profit_yuan": 8.0,
                "new_sku_entry_cost_yuan": 120.0,
            },
        },
        config_dir=tmp_path,
    )
    assert be_pos["monthly_fulfillment_cost_per_store_yuan"] == "180.00"
    assert be_pos["store_monthly_breakeven_sales_yuan"] == "1500.00"
    assert be_pos["new_sku_breakeven_units"] == "15.0"

    be_neg = M.execute_expert_membership_mcp_tool(
        viewer=_make_viewer("boss"),
        membership=active_view,
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args={"visit_delivery_cost_yuan": 45.0, "monthly_visits": 4, "gross_margin_pct": -2.0},
        config_dir=tmp_path,
    )
    assert be_neg["store_monthly_breakeven_sales_yuan"] is None
    assert "无法靠扩量保本" in be_neg["breakeven_interpretation"]

    # ops 无权调毛利保本线算子，但可调同行对标；sales 全禁
    with pytest.raises(PermissionError):
        M.execute_expert_membership_mcp_tool(
            viewer=_make_viewer("ops"),
            membership=active_view,
            tool_name="expert_mcp_store_breakeven_and_sku_btkq",
            raw_args={"gross_margin_pct": 12.0},
            config_dir=tmp_path,
        )
    bench = M.execute_expert_membership_mcp_tool(
        viewer=_make_viewer("ops"),
        membership=active_view,
        tool_name="expert_mcp_fmcg_benchmark",
        raw_args={"category_type": "beverage"},
        config_dir=tmp_path,
    )
    assert bench["benchmark"]["category_label"] == "饮料/凉茶/水饮"
    with pytest.raises(PermissionError):
        M.execute_expert_membership_mcp_tool(
            viewer=_make_viewer("sales"),
            membership=active_view,
            tool_name="expert_mcp_fmcg_benchmark",
            raw_args={"category_type": "beverage"},
            config_dir=tmp_path,
        )


def test_pure_harness_mounts_expert_mcp_and_eliminates_legacy_card_pollution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        H,
        "_egress_lock_status",
        lambda *_a, **_k: EgressLockStatus(
            locked=False, reason="", global_env_locked=False, tenant_v2_locked=False
        ),
    )
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: "fake-key")

    class _Toolset:
        def get_company_overview(self, **_kw: Any) -> dict[str, Any]:
            return {
                "tool": "get_company_overview",
                "tenant_id": TID,
                "role": "boss",
                "data": {
                    "period": {
                        "period_start": "2026-12-01",
                        "period_end": "2027-01-01",
                        "as_of_date": "2026-12-18",
                    },
                    "kpi": {
                        "net_sales_cents": 225270000,
                        "returns_cents": 67320000,
                        "return_rate_pct": 23.0,
                        "gross_profit_one_cents": -6120000,
                        "gross_margin_one_pct": -2.0,
                    }
                },
            }

    # 故意构造一个塞满旧报表老卡指标/按钮/追问的 local_draft，验证 Harness 绝不继承这些老卡垃圾
    polluted_draft = AdvisorChatResponse(
        intent="overview",
        intent_label="这段时间生意全貌",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply="旧卡片文案",
        metrics=[AdvisorMetric(label="旧卡指标", value="999万")],
        actions=[AdvisorAction(label="旧卡跳转", kind="tab", target="overview")],
        suggestions=[AdvisorSuggestion(label="旧卡追问", prompt="旧追问")],
    )
    hcfg = H.HarnessSettings(enabled=True, plaintext_consent=True, tenant_id=TID)
    active_cfg = _make_cfg(instance_id="inst_demo_001", activated_at="2026-12-08T10:00:00+08:00")
    active_membership = M.ExpertMembershipView(
        status="active",
        enabled=True,
        mcp_mounted=True,
        plan_label="合成专家会员",
        subscription_id="sub_wo61_mounted",
        code_masked="签名票已核验",
        mcp_base_url="",
        activated_at="2026-12-19T10:00:00+08:00",
        expires_at="2027-12-19T23:59:59+08:00",
        expires_date="2027-12-19",
        days_remaining=365,
        consent_accepted=True,
        zero_egress_locked=False,
        tools=list(M.EXPERT_MCP_CATALOG),
        activation_source="legacy_migration",
        status_reason="active",
    )
    monkeypatch.setattr(
        H, "resolve_expert_membership_view", lambda **_kwargs: active_membership
    )

    seen_bodies: list[dict[str, Any]] = []

    def planned(metric: str, tools: list[str]) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "metric": metric,
                                "entity_dim": "company",
                                "period": {
                                    "period_start": "2026-12-01",
                                    "period_end": "2027-01-01",
                                    "as_of_date": "2026-12-18",
                                },
                                "scope": {},
                                "evidence_required": ["ledger_fact"] if tools else [],
                                "relevant_tools": tools,
                                "clarification_question": "",
                            }
                        )
                    }
                }
            ]
        }

    replies = [
        planned("conversation", []),
        # 第 1 轮：打招呼「你好」，零工具自然回复，绝不混入 polluted_draft 的旧卡指标与旧卡标题
        {
            "choices": [
                {"message": {"content": "你好！我是你的快消经营参谋，随时帮你查账或做渠道诊断。"}}
            ]
        },
        planned("net_sales", ["get_company_overview", "expert_mcp_channel_diagnosis"]),
        # 第 2 轮：联合调用本机账本 + 专家会员 MCP
        {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "get_company_overview", "arguments": "{}"},
                            },
                            {
                                "id": "c2",
                                "type": "function",
                                "function": {
                                    "name": "expert_mcp_channel_diagnosis",
                                    "arguments": json.dumps(
                                        {
                                            "issue_scenario": "high_return_rate",
                                            "category_type": "beverage",
                                            "return_rate_pct": 23.0,
                                            "gross_margin_pct": -2.0,
                                        }
                                    ),
                                },
                            },
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "content": (
                            "公司当前最大问题是销退率达 23.0%（退货 67.32万元）"
                            "且前台毛利率为 -2.0%。\n"
                            "- 对照新经销快消专家诊断，销退率远超 3%~6% 健康区间，"
                            "须先排查压货冲退并锁死倒挂底价。"
                        )
                    }
                }
            ]
        },
    ]

    def _mock_llm(req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(req.content))
        return httpx.Response(200, json=replies.pop(0))

    cli = httpx.Client(transport=httpx.MockTransport(_mock_llm))
    monkeypatch.setattr(
        H, "_make_pinned_client", lambda base, **_kw: (cli, base.rstrip("/"), False, False)
    )

    # 轮次 1：「你好」
    greet_res = H.run_advisor_harness(
        viewer=_make_viewer("boss"),
        authenticated_role="boss",
        lens_switched=False,
        cfg=active_cfg,
        harness_cfg=hcfg,
        local_draft=polluted_draft,
        message="你好",
        config_dir=tmp_path,
        toolset=_Toolset(),
    )
    assert greet_res.engine_mode == "byok_harness"
    assert greet_res.intent_label == "AI 参谋"
    assert "快消经营参谋" in greet_res.reply
    assert greet_res.metrics == [], "零工具寒暄轮绝不继承旧卡 6 宫格指标"
    assert greet_res.actions == [], "零工具寒暄轮绝不继承旧卡固定跳转按钮"
    assert greet_res.suggestions == [], "绝不附带旧卡固定继续追问按钮"

    # 会员目录为 22 本机 + 3 专家；每轮实际只下发 query_plan 选择的工具
    assert len(H._allowed_tools_for_role("boss")) == 22
    assert len(H.EXPERT_MCP_TOOL_SPECS) == 3

    # 轮次 2：本机查账 + 新经销专家会员 MCP 联合诊断
    diag_res = H.run_advisor_harness(
        viewer=_make_viewer("boss"),
        authenticated_role="boss",
        lens_switched=False,
        cfg=active_cfg,
        harness_cfg=hcfg,
        local_draft=polluted_draft,
        message="现在公司最大的问题是什么？结合专家方法论帮我诊断一下",
        chat_history=[
            AdvisorChatHistoryItem(role="user", content="你好"),
            AdvisorChatHistoryItem(role="assistant", content=greet_res.reply),
        ],
        config_dir=tmp_path,
        toolset=_Toolset(),
        scope_defaults={
            "period_start": "2026-12-01",
            "period_end": "2027-01-01",
            "as_of_date": "2026-12-18",
        },
    )
    tool_requests = [body for body in seen_bodies if "tools" in body]
    assert len(tool_requests) == 2
    for request in tool_requests:
        mounted_names = [t["function"]["name"] for t in request["tools"]]
        assert set(mounted_names) == {"get_company_overview", "expert_mcp_channel_diagnosis"}
    assert diag_res.engine_mode == "byok_harness"
    assert diag_res.intent_label == "AI 参谋 · 专家会员 MCP"
    assert [t.tool for t in diag_res.tool_trace] == [
        "get_company_overview",
        "expert_mcp_channel_diagnosis",
    ]
    assert all(t.ok for t in diag_res.tool_trace)
    assert diag_res.suggestions == []
    assert "会员期内不限次" in diag_res.disclosure


def test_frontend_pure_conversational_bubble_and_membership_mcp_ui_without_credits() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary unavailable")
    js_path = json.dumps(str(COCKPIT_STATIC / "ai_advisor.js"))
    script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({js_path}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: String(tag || 'DIV').toUpperCase(), className: '', id: '', textContent: '',
    type: '', value: '', checked: false, disabled: false, style: {{}}, attributes: {{}},
    children: [], parentNode: null, listeners: {{}}, isConnected: true,
    classList: {{
      _set: new Set(),
      add(...xs) {{ xs.forEach((x) => this._set.add(x)); }},
      remove(...xs) {{ xs.forEach((x) => this._set.delete(x)); }},
      contains(x) {{ return this._set.has(x); }},
      toggle(x, f) {{
        if (f === undefined) {{
          if (this._set.has(x)) this._set.delete(x); else this._set.add(x);
        }} else if (f) {{ this._set.add(x); }} else {{ this._set.delete(x); }}
      }},
    }},
    appendChild(ch) {{ if (ch) {{ ch.parentNode = this; this.children.push(ch); }} return ch; }},
    removeChild(ch) {{
      const i = this.children.indexOf(ch);
      if (i >= 0) this.children.splice(i, 1);
      if (ch) ch.parentNode = null;
      return ch;
    }},
    replaceChildren(...nodes) {{
      this.children.forEach((c) => {{ if (c) c.parentNode = null; }});
      this.children = [];
      nodes.forEach((n) => this.appendChild(n));
    }},
    setAttribute(k, v) {{ this.attributes[k] = String(v); }},
    getAttribute(k) {{ return this.attributes[k] || null; }},
    addEventListener(ev, fn) {{
      if (!this.listeners[ev]) this.listeners[ev] = [];
      this.listeners[ev].push(fn);
    }},
    click() {{
      (this.listeners.click || []).forEach((fn) => fn({{ preventDefault() {{}}, target: this }}));
    }},
    focus() {{}}, scrollIntoView() {{}},
    get firstChild() {{ return this.children[0] || null; }},
  }};
}}
function findAll(root, pred, out = []) {{
  if (!root) return out;
  if (pred(root)) out.push(root);
  (root.children || []).forEach((c) => findAll(c, pred, out));
  return out;
}}
function collectText(node, out = []) {{
  if (!node) return out;
  if (node.textContent) out.push(node.textContent);
  (node.children || []).forEach((c) => collectText(c, out));
  return out;
}}

const bodyEl = makeEl('body');
const idMap = new Map();
function registerIds(node) {{
  if (node && node.id) idMap.set(node.id, node);
  (node && node.children || []).forEach(registerIds);
}}

const statusPayload = {{
  eligible_for_cloud: true, can_manage: true, cloud_enabled: true, activated: true,
  byok_enabled: true, byok_harness_enabled: true,
  byok_harness_consent_at: '2026-12-19T10:00:00+08:00',
  byok_provider: 'deepseek', byok_base_url: 'https://api.deepseek.com/v1',
  byok_model: 'deepseek-chat', byok_has_api_key: true,
  wallet: {{ balance_credits: 2025 }},
  expert_membership: {{
    status: 'active', enabled: true, mcp_mounted: true,
    plan_label: '新经销快消专家智囊年度订阅会员',
    expires_date: '2027-12-07', days_remaining: 353, consent_accepted: true,
    tools: [
      {{
        name: 'expert_mcp_channel_diagnosis',
        label: '快消渠道专家深度诊断 MCP',
        description: '渠道处方',
      }},
    ],
  }},
  byok_providers: {{
    deepseek: {{
      label: 'DeepSeek',
      base_url: 'https://api.deepseek.com/v1',
      default_model: 'deepseek-chat',
    }},
  }},
}};

const finalResp = {{
  intent: 'harness_chat', intent_label: 'AI 参谋 · 专家会员 MCP',
  engine_mode: 'byok_harness', role: 'boss',
  reply: '公司当前销退率 23.0%，毛利率 -2.0%。\\n建议立即核对返利台账并约谈头部退货大户。',
  bullets: ['严控裸价倒挂开单', '将二批大户与终端门店分池考核'],
  metrics: [{{ label: '旧卡残留测试', value: '225.27万' }}],
  actions: [{{ label: '旧卡跳转测试', kind: 'tab', target: 'overview' }}],
  suggestions: [{{ label: '旧卡追问测试', prompt: '测试' }}],
  doc_refs: [],
  disclosure: '自有大模型智能工具查账（deepseek-chat · 已调新经销专家会员 MCP）',
  tool_trace: [
    {{
      tool: 'get_company_overview', label: '经营全貌', ok: true,
      duration_ms: 85, args: {{}}, summary: '返回 1 组数据',
    }},
    {{
      tool: 'expert_mcp_channel_diagnosis', label: '快消渠道深度诊断 [会员MCP]',
      ok: true, duration_ms: 12, args: {{ return_rate_pct: 23 }},
      summary: '已返回新经销专家会员 MCP 研判',
    }},
  ],
}};

const enc = new TextEncoder();
const fetchBodies = [];
const postCalls = [];
const sandbox = {{
  window: null,
  document: {{
    readyState: 'complete',
    documentElement: {{ getAttribute: () => 'light' }},
    body: bodyEl,
    createElement: (t) => makeEl(t),
    querySelectorAll: () => [],
    addEventListener: () => {{}},
    getElementById: (id) => {{ registerIds(bodyEl); return idMap.get(id) || null; }},
  }},
  URLSearchParams, TextDecoder, TextEncoder, AbortController, console,
  setTimeout: () => 1, clearTimeout: () => {{}}, setInterval: () => 1, clearInterval: () => {{}},
  fetch: async (_url, opts) => {{
    fetchBodies.push(JSON.parse(opts.body));
    const frameObj = {{ type: 'final', response: finalResp }};
    const sse = 'event: final\\ndata: ' + JSON.stringify(frameObj) + '\\n\\n';
    let done = false;
    return {{
      ok: true, status: 200, headers: {{ get: () => null }},
      body: {{
        getReader() {{
          return {{
            cancel: () => Promise.resolve(),
            async read() {{
              if (done) return {{ done: true }};
              done = true;
              return {{ done: false, value: enc.encode(sse) }};
            }},
          }};
        }},
      }},
    }};
  }},
  SMBAPI: {{
    cockpitBuild: 'wo61build',
    withDemo: (u) => u,
    get: async () => JSON.parse(JSON.stringify(statusPayload)),
    post: async (url, payload) => {{
      postCalls.push({{ url, payload }});
      if (url.indexOf('/membership/activate') >= 0) {{
        statusPayload.expert_membership.expires_date = '2028-12-31';
        return statusPayload.expert_membership;
      }}
      return {{ ok: true }};
    }},
  }},
}};
sandbox.window = sandbox;
sandbox.global = sandbox;
vm.runInNewContext(code, sandbox);

(async () => {{
  const tick = () => new Promise((r) => setImmediate(r));
  sandbox.SMBAIAdvisor.init({{
    getRole: () => 'boss', isDemo: () => false,
    getFilters: () => ({{
      period_start: '2026-09-20', period_end: '2026-12-19', as_of_date: '2026-12-18',
    }}),
  }});
  sandbox.SMBAIAdvisor.open();
  await tick();
  await tick();

  const barNode = sandbox.document.getElementById('zk-advisor-cloud-bar');
  const barText = collectText(barNode).join(' | ');
  const starterCards = findAll(bodyEl, (n) => n.className === 'zk-starter-card');
  const welcomeChips = findAll(bodyEl, (n) => n.className === 'zk-chip');
  welcomeChips[0].click();
  await tick();
  await tick();

  const kpiCards = findAll(bodyEl, (n) => String(n.className || '').indexOf('zk-kpi-card') >= 0);
  const tabBtns = findAll(bodyEl, (n) => n.className === 'zk-act-btn');
  const sugBoxes = findAll(bodyEl, (n) => n.className === 'zk-sug-box');
  const mcpPills = findAll(
    bodyEl, (n) => n.className === 'zk-b-mcp-pill'
  ).map((n) => n.textContent);

  // 打开专家会员 MCP 订阅弹窗并续期
  const memBtn = sandbox.document.getElementById('zk-mcp-membership-btn');
  memBtn.click();
  const modalNode = sandbox.document.getElementById('zk-cloud-modal');
  const modalBeforeText = collectText(modalNode).join(' | ');
  const codeInp = sandbox.document.getElementById('zk-mcp-sub-code-input');
  codeInp.value = 'zkm1.official.payload.sig';
  const actBtn = sandbox.document.getElementById('zk-mcp-sub-activate-btn');
  actBtn.click();
  await tick();
  await tick();

  console.log(JSON.stringify({{
    barText,
    starterCardCount: starterCards.length,
    firstFetchBody: fetchBodies[0],
    kpiCardCount: kpiCards.length,
    tabBtnCount: tabBtns.length,
    sugBoxCount: sugBoxes.length,
    mcpPills,
    modalBeforeText,
    postCalls,
  }}));
}})().catch((e) => {{ console.error(e); process.exit(2); }});
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STDOUT={proc.stdout}\nSTDERR={proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    # 1) 顶栏彻底无「专家积分」、无 5 档模式切换，清晰展示大模型 + 专家会员 MCP 有效期
    assert "专家积分" not in out["barText"]
    assert "2025" not in out["barText"]
    assert "deepseek-chat 对话已就绪" in out["barText"]
    assert "专家会员 MCP 已挂载 · 至 2027-12-07" in out["barText"]

    # 2) 欢迎气泡彻底无 4 宫格老卡，点击提示词直接以无预设 intent 进入 DeepSeek Harness 流式对话
    assert out["starterCardCount"] == 0
    assert "intent" not in out["firstFetchBody"]
    assert out["firstFetchBody"]["advisor_channel"] == "byok"

    # 3) 对话气泡无 6 宫格 KPI 老卡、无固定跳转按钮、无固定追问条，且展示专家会员 MCP 标识
    assert out["kpiCardCount"] == 0
    assert out["tabBtnCount"] == 0
    assert out["sugBoxCount"] == 0
    assert "新经销专家会员 MCP" in out["mcpPills"]

    # 4) 订阅弹窗无积分充值，直连 /api/workbench/advisor/membership/activate
    assert "积分充值" not in out["modalBeforeText"]
    assert "专家会员 MCP（订阅制）" in out["modalBeforeText"]
    assert out["postCalls"][0]["url"] == "/api/workbench/advisor/membership/activate"
    assert out["postCalls"][0]["payload"]["subscription_code"] == "zkm1.official.payload.sig"
