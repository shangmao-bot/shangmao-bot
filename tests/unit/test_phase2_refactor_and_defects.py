"""Phase 2 结构瘦身与六项隐患修复回归单测。

覆盖：
1. `updater/trust.py`: 禁止环境变量或额外公钥覆盖内置官方 `OFFICIAL_DEFAULT_KEY_ID`；
2. `scripts/reconcile_alembic_public_v14.py`: 解析迁移连接串前先加载实例运行环境；
3. 前端三大缺陷防护：
   - `unified_nav.js` 经典入口使用 `/?classic=1`（防止手机 UA 跳转死循环）；
   - `radar.js` `csvSafeCell` 中和公式注入（`=`, `+`, `-`, `@`, `\t`, `\r`）并转义双引号；
   - `app.js` 演示角色切换前调用 `SMBCharts.disposeAll()` 释放 ECharts 实例；
4. `cli.py` / `cockpit_queries.py` / `adapters/_common.py` 拆解后门面重导出与公共函数正确性。
"""

from __future__ import annotations

import base64
import importlib.util
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from shangmao.connectors.adapters._common import (
    _cents_to_yuan_str,
    _extract_date_from_filename,
    _fmt_price_preserve,
    _fmt_qty,
    _fmt_yuan,
    _is_csv_subtotal_row,
    _parse_qty_with_unit,
    _round_cents,
    _split_reps,
)
from shangmao.updater.trust import (
    OFFICIAL_DEFAULT_KEY_ID,
    SignatureVerificationError,
    resolve_trusted_pubkeys,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def _fake_b64_pubkey(seed_byte: int = 7) -> str:
    return base64.b64encode(bytes([seed_byte]) * 32).decode("ascii")


def test_updater_trust_blocks_override_of_official_key_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """SMB_EXTRA_TRUSTED_PUBKEY 与 extra_pubkeys 均不得覆盖官方内置公钥 ID。"""
    evil_b64 = _fake_b64_pubkey(9)

    monkeypatch.setenv("SMB_EXTRA_TRUSTED_PUBKEY", f"{OFFICIAL_DEFAULT_KEY_ID}:{evil_b64}")
    with pytest.raises(SignatureVerificationError, match=r"禁止.*官方.*公钥标识"):
        resolve_trusted_pubkeys()

    monkeypatch.delenv("SMB_EXTRA_TRUSTED_PUBKEY", raising=False)
    with pytest.raises(SignatureVerificationError, match=r"禁止.*官方.*公钥标识"):
        resolve_trusted_pubkeys(extra_pubkeys={OFFICIAL_DEFAULT_KEY_ID: evil_b64})

    # 带首尾空白的官方 key_id 也必须 strip 后 Fail-Closed 拦截
    with pytest.raises(SignatureVerificationError, match=r"禁止.*官方.*公钥标识"):
        resolve_trusted_pubkeys(extra_pubkeys={f" {OFFICIAL_DEFAULT_KEY_ID} ": evil_b64})

    # 正常附加非官方企业私有 key_id 仍可正常加载，且官方公钥完整保留
    good_b64 = _fake_b64_pubkey(3)
    keys = resolve_trusted_pubkeys(extra_pubkeys={"corp-private-2026": good_b64})
    assert OFFICIAL_DEFAULT_KEY_ID in keys
    assert "corp-private-2026" in keys


def test_reconcile_alembic_public_v14_loads_instance_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """桥接脚本解析迁移连接串前必须先调用 load_instance_runtime_env()。"""
    script_path = REPO_ROOT / "scripts" / "reconcile_alembic_public_v14.py"
    spec = importlib.util.spec_from_file_location("reconcile_v14_mod", script_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["reconcile_v14_mod"] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop("reconcile_v14_mod", None)

    called: list[bool] = []

    def _fake_load_env() -> None:
        called.append(True)
        monkeypatch.setenv("SMB_MIGRATION_DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1/db")

    monkeypatch.delenv("SMB_MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.delenv("SMB_DATABASE_URL", raising=False)
    monkeypatch.setattr("shangmao.instance_env.load_instance_runtime_env", _fake_load_env)

    resolved = mod._resolve_migration_url(None)
    assert called == [True]
    assert resolved == "postgresql+psycopg://u:p@127.0.0.1/db"


def test_frontend_defects_mobile_loop_csv_formula_and_echarts_dispose() -> None:
    """验证移动端经典入口防死循环、雷达 CSV 公式注入中和与角色切换图表销毁。"""
    nav_js = (
        REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit" / "unified_nav.js"
    ).read_text(encoding="utf-8")
    assert 'withDemo("/?classic=1")' in nav_js
    assert 'withDemo("/")' not in nav_js

    app_js = (
        REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit" / "app.js"
    ).read_text(encoding="utf-8")
    assert "const C = global.SMBCharts;" in app_js
    assert "SMBCockpitCharts" not in app_js
    assert (
        'state.lastTabPayload = null;\n'
        '        overviewAlertSeq += 1;\n'
        '        if (C && typeof C.disposeAll === "function") C.disposeAll();\n'
        '        closeDrawer();'
    ) in app_js

    # 用 Node 实际执行 radar.js 中的 csvSafeCell 逻辑验证公式中和与双引号转义
    radar_js = (
        REPO_ROOT / "src" / "shangmao" / "api" / "static" / "radar" / "radar.js"
    ).read_text(encoding="utf-8")
    assert "function csvSafeCell(" in radar_js

    node_script = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("function csvSafeCell(");
const end = src.indexOf("\n  }\n", start);
if (start < 0 || end < 0) { console.error("csvSafeCell not found"); process.exit(2); }
const fnSrc = src.slice(start, end + 4);
const fn = new Function(fnSrc + "; return csvSafeCell;")();
const cases = [
  ["=CMD|' /C calc'!A0", "\"'=CMD|' /C calc'!A0\""],
  ["+1+1", "\"'+1+1\""],
  ["-2+3", "\"'-2+3\""],
  ["@SUM(A1:A2)", "\"'@SUM(A1:A2)\""],
  ["\t=1", "\"'\t=1\""],
  ["普通\"门店\",A", "\"普通\"\"门店\"\",A\""],
  [null, "\"\""],
];
for (const [inp, exp] of cases) {
  const got = fn(inp);
  if (got !== exp) {
    console.error("FAIL:", JSON.stringify(inp), "got", got, "exp", exp);
    process.exit(1);
  }
}
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(REPO_ROOT / "src/shangmao/api/static/radar/radar.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_split_facades_preserve_reexports_and_common_adapter_helpers() -> None:
    """验证 cli.py / cockpit_queries.py 门面重导出完整，且适配器公共底座函数口径一致。"""
    from shangmao import cli
    from shangmao.api import cockpit_queries

    for sym in ("main", "doctor", "_UvicornSigRedactFilter", "_requirement_applies"):
        assert hasattr(cli, sym), f"cli 缺少向后兼容符号: {sym}"

    for sym in (
        "CockpitFilters",
        "resolve_filters",
        "table_has_rows",
        "query_bootstrap",
        "query_overview",
        "query_weekly",
        "query_operations",
        "query_products",
        "query_efficiency",
        "query_data_ontology",
        "issue_detail_link",
        "_pick_num_or_none",
    ):
        assert hasattr(cockpit_queries, sym), f"cockpit_queries 缺少向后兼容符号: {sym}"

    # 适配器公共层核心数值/日期/拆分函数
    assert _fmt_yuan(Decimal("12.345")) == "12.35"
    assert _cents_to_yuan_str(1235) == "12.35"
    assert _round_cents(Decimal("123.5")) == 124
    assert _fmt_qty(Decimal("10.000")) == "10"
    assert _fmt_qty(Decimal("10.250")) == "10.25"
    assert _fmt_price_preserve(Decimal("1.2345")) == "1.2345"
    assert _fmt_price_preserve(Decimal("1.20")) == "1.20"
    assert _extract_date_from_filename(Path("inventory_20260930.csv")) == "2026-09-30"
    assert _extract_date_from_filename(Path("inventory_20260230.csv")) is None
    assert _parse_qty_with_unit("50箱") == (Decimal("50"), "箱")
    assert _split_reps("张三，李四；王五 / 赵六|钱七") == ["张三", "李四", "王五", "赵六", "钱七"]
    assert _is_csv_subtotal_row(["合计", "100", "200.00"]) is True
    assert _is_csv_subtotal_row(["SKU001", "可乐", "10"]) is False
