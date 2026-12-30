"""WO-62 前端 Pure Harness 请求、门禁与自然对话渲染回归。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_wo60_advisor_harness_unit import _FRONTEND_JS

pytestmark = pytest.mark.unit

COCKPIT_STATIC = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "shangmao"
    / "api"
    / "static"
    / "cockpit"
)


def _run_node(script: str) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary unavailable in current environment")
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    assert lines
    return json.loads(lines[-1])


def _js_function(name: str) -> str:
    source = (COCKPIT_STATIC / "ai_advisor.js").read_text(encoding="utf-8")
    match = re.search(
        rf"    function {re.escape(name)}\([^)]*\) \{{.*?\n    \}}",
        source,
        flags=re.DOTALL,
    )
    assert match is not None, f"缺少待测前端函数 {name}"
    return match.group(0)


def test_frontend_pure_guards_and_directives() -> None:
    script = f"""
let demo = false;
let offline = false;
let restricted = false;
let activeRole = 'boss';
let cloudStatus = {{ byok_harness_enabled: true }};
function isDemoMode() {{ return demo; }}
function isOfflineStandalone() {{ return offline; }}
function isRestrictedLensActive() {{ return restricted; }}
function getActiveLensRole() {{ return activeRole; }}
{_js_function('isPureHarnessActive')}
{_js_function('shouldUseHarnessStream')}
const out = {{}};
out.paidAndPolish = shouldUseHarnessStream({{
  advisor_channel: 'byok', forbid_paid: true, forbid_polish: true,
  prev_scope: {{ forbid_remote: false, forbid_paid: true, forbid_polish: true }},
}});
out.auto = shouldUseHarnessStream({{ advisor_channel: 'auto' }});
out.local = shouldUseHarnessStream({{ advisor_channel: 'local' }});
out.remote = shouldUseHarnessStream({{ advisor_channel: 'byok', forbid_remote: true }});
out.confirmed = shouldUseHarnessStream({{
  advisor_channel: 'byok', trigger_source: 'user_confirmed',
}});
cloudStatus = {{ byok_harness_enabled: false }};
out.disabled = shouldUseHarnessStream({{ advisor_channel: 'byok' }});
cloudStatus = {{ byok_harness_enabled: true }};
demo = true;
out.demo = shouldUseHarnessStream({{ advisor_channel: 'byok' }});
demo = false;
offline = true;
out.offline = shouldUseHarnessStream({{ advisor_channel: 'byok' }});
offline = false;
activeRole = 'sales';
out.sales = shouldUseHarnessStream({{ advisor_channel: 'byok' }});
activeRole = 'finance';
restricted = true;
out.lens = shouldUseHarnessStream({{ advisor_channel: 'byok' }});
console.log(JSON.stringify(out));
"""
    out = _run_node(script)
    assert out["paidAndPolish"] is True
    assert out["auto"] is True
    for guard in (
        "local",
        "remote",
        "confirmed",
        "disabled",
        "demo",
        "offline",
        "sales",
        "lens",
    ):
        assert out[guard] is False, guard


def test_frontend_paid_polish_two_turns_have_clean_payload_and_no_kpi_grid() -> None:
    first_question = "今年促销不要乱花费用，只要名单别给建议，把倒挂亏钱品列出来"
    second_question = "那亏钱的门店呢"
    script = _FRONTEND_JS.replace(
        "await sandbox.SMBAIAdvisor.ask('本期卖了多少？', '');",
        f"await sandbox.SMBAIAdvisor.ask({json.dumps(first_question)}, '');",
        1,
    ).replace(
        "await sandbox.SMBAIAdvisor.ask('那库存呢？', '');",
        f"await sandbox.SMBAIAdvisor.ask({json.dumps(second_question)}, '');",
        1,
    )
    script = script.replace(
        "reply: '本期净销售 ¥11,987.90。', metrics: [], bullets: ['库存临期状态待核'],",
        "reply: '本期净销售 ¥11,987.90。', "
        "metrics: [{ label: '旧指标', value: '1', tone: 'neutral', sub: '' }], "
        "bullets: ['库存临期状态待核'],",
        1,
    )
    script = script.replace(
        "const secondPost = postCalls[1] ? postCalls[1].payload : null;",
        "const secondPost = postCalls[1] ? postCalls[1].payload : null;\n"
        "  const secondBody = secondFetch || secondPost;",
        1,
    )
    script = script.replace(
        "    readerCancelCount,\n",
        "    secondBody,\n"
        "    legacyKpiGridCount: findAll(\n"
        "      bodyEl, (n) => String(n.className || '').indexOf('zk-kpi-grid') >= 0\n"
        "    ).length,\n"
        "    readerCancelCount,\n",
        1,
    )
    script = script.replace(
        "__JS_PATH__", json.dumps(str(COCKPIT_STATIC / "ai_advisor.js"))
    ).replace("__MODE__", json.dumps("on"))
    out = _run_node(script)
    assert out["fetchCount"] == 2, out
    assert out["postCount"] == 0, out
    for body in (out["firstBody"], out["secondBody"]):
        assert body is not None
        assert "prev_scope" not in body
        assert "prev_intent" not in body
        assert "forbid_paid" not in body or body["forbid_paid"] is False
        assert "forbid_polish" not in body or body["forbid_polish"] is False
        assert body["advisor_channel"] == "byok"
    assert out["secondBody"]["chat_history"] == [
        {"role": "user", "content": first_question},
        {
            "role": "assistant",
            "content": "本期净销售 ¥11,987.90。；库存临期状态待核",
        },
    ]
    assert out["legacyKpiGridCount"] == 0
    assert out["badges"][-2:] == ["自有大模型 · 工具查账"] * 2
