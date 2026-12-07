"""可执行业务不变量 SQL 口径 Lint（Phase 1 Guardrail）。

将核心财务/库存不变量变成自动化静态门禁，防止后续迭代新增 SQL 漏掉状态过滤：
1. 任何 SELECT 引用 `std_returns` 的查询，必须显式包含 `return_status` 过滤，
   或进入有明确业务/工程理由的只减不增白名单；
2. 任何 SELECT 引用 `std_purchase_orders` 的查询，必须显式包含 `po_status` 过滤，
   或进入只减不增白名单；
3. 验证 `0031_warehouse_damaged_not_sellable_guard.py` 存在且锁死残次仓不可售 DB 约束。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PKG_ROOT = REPO_ROOT / "src" / "shangmao"
pytestmark = pytest.mark.unit

# (rel_path, enclosing_function_or_module) -> 明确豁免理由（只减不增）
_STD_RETURNS_STATUS_ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "api/cockpit_queries_core.py",
        "table_has_rows",
    ): "存在性探测，仅判当前角色是否有可见退货明细",
    ("ingest/tabular_importer.py", "_map_to_std"): "导入查重映射，需覆盖全部状态防重复单号",
    ("modules/sanitizer.py", "<module>"): "隐私脱敏词典提取全部单据号（含待审/驳回）",
    ("ontology/quarantine.py", "replay_quarantine"): "挂起单回放按单号定位原单",
    (
        "reconcile/freeze.py",
        "recalc_and_disclose",
    ): "跨月差异披露需列示状态变动退货原单（如确认转驳回）",
    (
        "semantic/gross_margin_waterfall.py",
        "<module>",
    ): "红冲审计与覆盖率检测需观察全量退货记录",
    # 历史遗留只减不增项（下次触达对应模块时应补齐 return_status = 'confirmed' 并移出本表）
    ("eval_v2/rolling_backtest.py", "<module>"): "遗留回测 SQL 棘轮冻结项",
    ("remote_brain/bridge.py", "invoke_churn_diagnosis"): "遗留断单计数棘轮冻结项",
    ("sales/local_fallback_lists.py", "compute_local_churn_alerts"): "遗留离线清单棘轮冻结项",
}

_STD_PO_STATUS_ALLOWLIST: dict[tuple[str, str], str] = {
    ("diagnosis/kb_feedback_v3.py", "collect_tenant_master_terms_db"): "脱敏词典收集全部供应商名",
    ("modules/sanitizer.py", "<module>"): "隐私脱敏词典收集全部采购单号与供应商",
    ("ontology/links.py", "_eval_party_rule"): "主体规则发现扫全量供应商名称",
    ("ontology/links.py", "discover_link_candidates"): "主体发现扫全量供应商名称",
    # 历史遗留只减不增项（看板采购视图待老板口径确认后收敛）
    ("api/cockpit_queries_l23.py", "query_procurement"): "遗留看板采购汇总棘轮冻结项",
}


def _scan_sql_calls_missing_guard(
    table_name: str, required_token: str
) -> set[tuple[str, str]]:
    pat = re.compile(rf"\b(?:FROM|JOIN)\s+{table_name}\b", re.IGNORECASE)
    found: set[tuple[str, str]] = set()
    for path in sorted(PKG_ROOT.rglob("*.py")):
        rel = path.relative_to(PKG_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

        def _visit(node: ast.AST, scope: str, cur_rel: str = rel) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = node.name
            elif isinstance(node, ast.Call):
                fn = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
                )
                if fn == "text" and node.args:
                    sql_src = ast.unparse(node.args[0])
                    if pat.search(sql_src) and required_token not in sql_src:
                        found.add((cur_rel, scope))
            for child in ast.iter_child_nodes(node):
                _visit(child, scope, cur_rel)

        _visit(tree, "<module>")
    return found


def test_sql_std_returns_requires_return_status_or_allowlist() -> None:
    actual = _scan_sql_calls_missing_guard("std_returns", "return_status")
    unexpected = sorted(actual - set(_STD_RETURNS_STATUS_ALLOWLIST))
    assert not unexpected, (
        "检测到新增查询引用 std_returns 却未过滤 return_status（应加 return_status = 'confirmed'，"
        "或若有 Fail-Closed 特殊理由请登记至 _STD_RETURNS_STATUS_ALLOWLIST）：\n"
        + "\n".join(f"  - {rel} :: {fn}" for rel, fn in unexpected)
    )


def test_sql_std_purchase_orders_requires_po_status_or_allowlist() -> None:
    actual = _scan_sql_calls_missing_guard("std_purchase_orders", "po_status")
    unexpected = sorted(actual - set(_STD_PO_STATUS_ALLOWLIST))
    assert not unexpected, (
        "检测到新增查询引用 std_purchase_orders 却未过滤 po_status（应加 po_status = 'confirmed'，"
        "或登记至 _STD_PO_STATUS_ALLOWLIST）：\n"
        + "\n".join(f"  - {rel} :: {fn}" for rel, fn in unexpected)
    )


def test_migration_0031_enforces_damaged_warehouse_not_sellable_guard() -> None:
    mig = (
        REPO_ROOT
        / "migrations"
        / "versions"
        / "0031_warehouse_damaged_not_sellable_guard.py"
    )
    assert mig.is_file()
    txt = mig.read_text(encoding="utf-8")
    assert "ck_std_warehouses_damaged_not_sellable" in txt
    assert "NOT VALID" in txt
    assert "VALIDATE CONSTRAINT" in txt
