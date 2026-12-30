"""WO-46 前端静态安全守卫：语法检查、零未转义 innerHTML / eval 与零外网 CDN。"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_STATIC_DIR = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "shangmao"
    / "api"
    / "static"
    / "cockpit"
)


def test_wo46_new_js_modules_strict_zero_innerhtml_and_xss_guard() -> None:
    """新建渲染器、通用组件与积木面板必须 100% 走 DOM API，严禁 innerHTML / eval / 内联事件。"""
    forbidden_patterns = (
        (r"\.innerHTML\b", "禁止在 WO-46 新模块中使用 innerHTML"),
        (r"\.outerHTML\b", "禁止使用 outerHTML"),
        (r"\binsertAdjacentHTML\b", "禁止使用 insertAdjacentHTML"),
        (r"\beval\s*\(", "禁止使用 eval"),
        (r"\bnew\s+Function\s*\(", "禁止使用 new Function"),
        (r"\bdocument\.write\s*\(", "禁止使用 document.write"),
        (r"javascript:", "禁止 javascript: 伪协议"),
        (r"\bon(?:click|error|load|mouseover)\s*=", "禁止拼接内联事件属性"),
    )
    for fname in ("widgets.js", "module_renderer.js", "module_builder.js", "target_profit.js"):
        src = (_STATIC_DIR / fname).read_text(encoding="utf-8")
        for pat, msg in forbidden_patterns:
            assert not re.search(pat, src, flags=re.IGNORECASE), f"{fname} 违规：{msg}"

    # 闭环 Opus 5.5 R2 P1-1：锁死 scatterQuadrant 与 donut 对 charts.js 的参数名契约
    renderer_src = (_STATIC_DIR / "module_renderer.js").read_text(encoding="utf-8")
    assert "xFormat:" not in renderer_src
    assert "yFormat:" not in renderer_src
    assert "formatX," in renderer_src
    assert "formatY," in renderer_src
    assert "fullLabel:" in renderer_src
    assert "centerValue," in renderer_src


def test_wo46_index_html_loads_scripts_in_order_and_zero_cdn() -> None:
    html = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', html, flags=re.IGNORECASE)
    order = [
        "/static/cockpit/echarts.min.js",
        "/static/cockpit/charts.js",
        "/static/cockpit/api.js",
        "/static/cockpit/widgets.js",
        "/static/cockpit/module_renderer.js",
        "/static/cockpit/module_builder.js",
        "/static/cockpit/target_profit.js",
        "/static/cockpit/app.js",
    ]
    assert "/static/cockpit/target_profit.css" in html
    positions = [html.index(src) for src in order]
    assert positions == sorted(positions), "cockpit/index.html 脚本加载顺序错误"


def test_wo46_all_cockpit_js_pass_node_syntax_check() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("本机未安装 node，跳过语法检查")
    for fname in (
        "api.js",
        "charts.js",
        "widgets.js",
        "module_renderer.js",
        "module_builder.js",
        "target_profit.js",
        "app.js",
    ):
        res = subprocess.run(
            [node, "--check", str(_STATIC_DIR / fname)],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"{fname} JS 语法错误:\n{res.stderr}"
