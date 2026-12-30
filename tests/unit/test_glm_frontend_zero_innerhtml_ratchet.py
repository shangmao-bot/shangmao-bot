"""前端纯 DOM 安全棘轮测试（防止 .innerHTML / insertAdjacentHTML / eval 回潮）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
STATIC_ROOT = REPO_ROOT / "src" / "shangmao" / "api" / "static"

# 只减不增历史债白名单：仅允许 legacy cockpit/app.js（上限 43 处，待按 Tab 专项重构为纯 DOM）
_LEGACY_INNERHTML_MAX: dict[str, int] = {
    "cockpit/app.js": 43,
}


def _iter_non_vendor_js() -> list[Path]:
    return [
        p
        for p in sorted(STATIC_ROOT.rglob("*.js"))
        if ".min." not in p.name and "echarts" not in p.name.lower()
    ]


def test_all_non_vendor_frontend_js_pass_node_syntax_and_zero_eval() -> None:
    files = _iter_non_vendor_js()
    assert len(files) >= 25
    for path in files:
        rel = path.relative_to(STATIC_ROOT).as_posix()
        proc = subprocess.run(
            ["node", "--check", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert proc.returncode == 0, f"node --check 失败 {rel}: {proc.stderr}"
        text = path.read_text(encoding="utf-8")
        assert "eval(" not in text, f"{rel} 严禁使用 eval("
        assert "insertAdjacentHTML" not in text, f"{rel} 严禁使用 insertAdjacentHTML"
        assert ".outerHTML" not in text, f"{rel} 严禁使用 .outerHTML"


def test_frontend_innerhtml_shrink_only_ratchet() -> None:
    files = _iter_non_vendor_js()
    violations: list[str] = []
    for path in files:
        rel = path.relative_to(STATIC_ROOT).as_posix()
        count = sum(1 for ln in path.read_text(encoding="utf-8").splitlines() if ".innerHTML" in ln)
        allowed = _LEGACY_INNERHTML_MAX.get(rel, 0)
        if count > allowed:
            violations.append(f"{rel}: actual={count} > allowed={allowed}")
    assert not violations, "检测到前端 JS .innerHTML 回潮：\n" + "\n".join(violations)
