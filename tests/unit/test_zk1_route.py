"""ZK1-02 单元测试：通道限制、否定指令优先、双否定防误杀与前端本机直查禁润色。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from shangmao.api.advisor_router import route_advisor_message

pytestmark = pytest.mark.unit

_ADV_JS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "shangmao"
    / "api"
    / "static"
    / "cockpit"
    / "ai_advisor.js"
)


@pytest.mark.parametrize(
    "question",
    [
        "只用本地，销售有什么建议",
        "只要本机，为什么销售额下降了",
        "不要上云，销售有什么建议",
        "不用云端，为什么销售额下降了",
        "别走云端，门店掉单怎么破局",
        "别扣积分，销售有什么建议",
        "不要扣积分，销售有什么建议",
        "不要扣积分，为什么毛利掉了",
        "别花钱，销售有什么建议",
        "不要花钱，为什么销售额下降了",
    ],
)
def test_zk1_02_explicit_channel_and_billing_negations_never_overridden(question: str) -> None:
    res = route_advisor_message(
        question,
        intent="overview",
        cloud_sensitive_signal_waiver=True,
        explicit_channel="auto",
    )
    assert res.decision == "local_free", (question, res)
    assert res.show_paid_cta is False, (question, res)
    assert getattr(res, "forbid_paid", False) is True, (question, res)
    assert getattr(res, "forbid_polish", False) is True, (question, res)


def test_zk1_02_double_negation_not_misclassified_as_disabling_analysis() -> None:
    r_causal = route_advisor_message(
        "不要只报数字，请分析销售下滑的原因",
        intent="overview",
        cloud_sensitive_signal_waiver=True,
        explicit_channel="auto",
    )
    assert r_causal.force_local_fact is False
    assert r_causal.decision == "confirm_expert", r_causal

    r_std = route_advisor_message(
        "别只看数据，销售提升有什么建议",
        intent="overview",
        cloud_sensitive_signal_waiver=True,
        explicit_channel="auto",
    )
    assert r_std.force_local_fact is False
    assert r_std.decision in ("auto_standard", "confirm_expert"), r_std


def test_zk1_02_frontend_local_channel_sets_allow_llm_polish_false() -> None:
    node = shutil.which("node")
    assert node is not None, "Node.js 必须可用以执行前端真实脚本校验"

    script = r"""
    const fs = require('fs');
    const vm = require('vm');
    const advSrc = fs.readFileSync(process.env.ADV_JS, 'utf8');

    const posted = [];
    const nodes = [];
    function mk(tag) {
      const n = {
        tagName: String(tag || 'DIV').toUpperCase(),
        id: '', className: '', textContent: '', value: '', type: '', title: '',
        disabled: false, checked: false, style: {}, children: [], attributes: {}, listeners: {},
        classList: {
          _s: new Set(),
          add(c) { this._s.add(c); },
          remove(c) { this._s.delete(c); },
          toggle(c, f) { if (f) this._s.add(c); else this._s.delete(c); },
          contains(c) { return this._s.has(c); },
        },
        appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
        removeChild(c) { this.children = this.children.filter((x) => x !== c); },
        replaceChildren(...a) { this.children = []; a.forEach((x) => this.appendChild(x)); },
        setAttribute(k, v) { this.attributes[k] = String(v); },
        getAttribute(k) { return this.attributes[k] || null; },
        addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
        click() { (this.listeners.click || []).forEach((fn) => fn({ target: this })); },
        focus() {},
      };
      nodes.push(n);
      return n;
    }

    const body = mk('body');
    const sandbox = {
      URLSearchParams, Promise, Date, Math, Number, String, Boolean, Array, Object, JSON, console,
      setTimeout: () => 0, clearTimeout() {},
      window: null,
      SMBAPI: {
        get: async () => ({
          activated: true, eligible: true, cloud_enabled: true,
          can_manage: true, byok_enabled: false,
          tariffs: { standard: 10, expert: 50 },
          billing_policy: {
            standard: 10, expert: 50, economy: 0,
            per_user_daily_auto_standard_cap: 100, config_version: 1,
          },
          wallet: { balance_credits: 500, tariff: { standard: 10, expert: 50 } },
        }),
        post: async (url, payload) => {
          posted.push({ url, payload: JSON.parse(JSON.stringify(payload)) });
          return {
            intent: 'overview', intent_label: '经营总览', engine_mode: 'deterministic',
            role: 'boss', role_label: '老板', reply: '本机已核结果',
            metrics: [], bullets: [], actions: [], suggestions: [],
            query_scope: {
              period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
            },
          };
        },
      },
      document: {
        readyState: 'complete',
        documentElement: { getAttribute: () => 'light' },
        body,
        createElement: mk,
        getElementById: (id) => nodes.find((x) => x.id === id) || null,
        querySelectorAll: () => [],
        addEventListener() {},
      },
      localStorage: {
        _m: {},
        getItem(k) { return Object.prototype.hasOwnProperty.call(this._m, k) ? this._m[k] : null; },
        setItem(k, v) { this._m[k] = String(v); },
        removeItem(k) { delete this._m[k]; },
      },
    };
    sandbox.window = sandbox;
    vm.runInNewContext(advSrc, sandbox);
    sandbox.SMBAIAdvisor.init({
      getRole: () => 'boss',
      isDemo: () => false,
      getFilters: () => ({
        period_start: '2026-09-01', period_end: '2026-10-01', as_of_date: '2026-09-30',
      }),
    });
    sandbox.SMBAIAdvisor.open();

    (async () => {
      await new Promise((r) => setImmediate(r));
      const localBtn = nodes.find(
        (x) => x.tagName === 'BUTTON' && x.textContent === '本机直查'
      );
      if (!localBtn) throw new Error('local channel button not found');
      localBtn.click();
      await sandbox.SMBAIAdvisor.ask('本月生意怎么样', 'overview');

      const autoBtn = nodes.find(
        (x) => x.tagName === 'BUTTON' && x.textContent === '智能匹配'
      );
      if (!autoBtn) throw new Error('auto channel button not found');
      autoBtn.click();
      await sandbox.SMBAIAdvisor.ask('本月生意怎么样', 'overview');

      process.stdout.write(JSON.stringify(posted));
    })().catch((e) => { console.error(e); process.exit(1); });
    """
    proc = subprocess.run(
        [node, "-e", script],
        env={"ADV_JS": str(_ADV_JS)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    posted = json.loads(proc.stdout)
    assert len(posted) == 2
    assert posted[0]["payload"]["advisor_channel"] == "local"
    assert posted[0]["payload"]["allow_llm_polish"] is False
    assert posted[1]["payload"]["advisor_channel"] == "auto"
    assert posted[1]["payload"]["allow_llm_polish"] is True


def test_zk1_04_preprocess_and_router_share_followup_and_timestamp_rules() -> None:
    from shangmao.api import advisor_router

    followups = [
        "那本月呢",
        "那今天呢",
        "那 9 月呢",
        "再往前一个月",
        "那这家店的净销售额是多少？",
    ]
    for msg in followups:
        pre_ok = advisor_router.preprocess_advisor_turn(
            msg, prev_intent="overview", prev_turn_age_seconds=600.0
        )
        rt_ok = advisor_router.route_advisor_message(
            msg, intent=pre_ok.effective_intent, prev_intent="overview", prev_turn_age_seconds=600.0
        )
        assert pre_ok.inherited_context is True, (msg, pre_ok)
        assert rt_ok.inherited_context is True, (msg, rt_ok)
        assert rt_ok.decision == "local_free", (msg, rt_ok)

        # 超过 10 分钟（601s）与未来时间戳（-30s）均严禁继承
        for bad_age in (601.0, -30.0):
            pre_bad = advisor_router.preprocess_advisor_turn(
                msg, prev_intent="overview", prev_turn_age_seconds=bad_age
            )
            rt_bad = advisor_router.route_advisor_message(
                msg,
                intent=pre_bad.effective_intent,
                prev_intent="overview",
                prev_turn_age_seconds=bad_age,
            )
            assert pre_bad.inherited_context is False, (msg, bad_age, pre_bad)
            assert rt_bad.inherited_context is False, (msg, bad_age, rt_bad)
