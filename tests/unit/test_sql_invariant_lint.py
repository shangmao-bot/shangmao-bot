"""可执行业务不变量 SQL 口径 Lint（Phase 1 Guardrail）。

将核心财务/库存不变量变成自动化静态门禁，防止后续迭代新增 SQL 漏掉状态过滤：
1. 任何 SELECT 引用 `std_returns` 的查询，必须显式包含 `return_status` 过滤，
   或进入有明确业务/工程理由的只减不增白名单；
2. 任何 SELECT 引用 `std_purchase_orders` 的查询，必须显式包含 `po_status` 过滤，
   或进入只减不增白名单；
3. 任何 SELECT 引用 `std_sales_orders` 的查询，必须显式包含 `order_status` 过滤，
   或进入只减不增白名单；
4. 验证 `0031_warehouse_damaged_not_sellable_guard.py` 存在且锁死残次仓不可售 DB 约束。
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
}

_STD_SALES_ORDER_STATUS_ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "api/cockpit_queries.py",
        "issue_detail_link",
    ): "单号签发详情链路按 doc_no 定位原单（支持未过账/挂起原单追查）",
    ("api/cockpit_queries.py", "query_bootstrap"): "引导页扫描可用月份及全量品类选项",
    ("api/cockpit_queries_core.py", "resolve_filters"): "默认日期探测取 MAX(business_date)",
    (
        "api/cockpit_queries_core.py",
        "table_has_rows",
    ): "存在性探测，仅判当前角色是否有可见销售订单明细",
    (
        "api/cockpit_queries_l23.py",
        "query_fulfillment",
    ): "履约签收汇总以 std_deliveries 为主表（其余订单行查询已过滤 confirmed/header_only）",
    ("cli_cmds/admin_ops.py", "doctor"): "命令行环境诊断统计总表行数",
    ("cli_cmds/runtime_ops.py", "_db_has_non_demo_data"): "启动检测是否存在非演示数据",
    (
        "diagnosis/chain_evidence.py",
        "fetch_erp_case_evidence_db",
    ): "配送单证据溯源关联原订单（主表为 std_deliveries，订单分支已过滤 confirmed）",
    (
        "eval_v2/rolling_backtest.py",
        "<module>",
    ): "退货来源订单成本左联接（主销量统计分支已强制 o.order_status = 'confirmed'）",
    ("ingest/tabular_importer.py", "_insert_delivery_line"): "导入配送明细按 doc_no 关联原订单 ID",
    ("ingest/tabular_importer.py", "_insert_return_line"): "导入退货明细按 doc_no 关联来源订单 ID",
    ("ingest/tabular_importer.py", "_map_to_std"): "导入查重映射，需覆盖全部状态防重复单号",
    ("ingest/tabular_importer.py", "_upsert_delivery_header"): (
        "导入配送单头按 doc_no 关联原订单 ID"
    ),
    ("ingest/tabular_importer.py", "_upsert_return_header"): "导入退货单头按 doc_no 关联原订单 ID",
    ("modules/sanitizer.py", "<module>"): "隐私脱敏词典提取全部单据号（含待审/已取消）",
    ("ontology/inspect.py", "inspect_ontology"): "本体体检统计全量记录",
    ("ontology/links.py", "_discover_links"): "外链发现扫全量单据号",
    ("ontology/links.py", "_eval_fulfillment_rule"): "履约规则扫描订单明细与配送联动",
    ("ontology/quarantine.py", "replay_quarantine"): "挂起单回放按单号定位原单",
    (
        "ontology/scenarios.py",
        "render_scenario_page",
    ): "场景页默认截止日取 MAX(business_date)",
    (
        "reconcile/freeze.py",
        "recalc_and_disclose",
    ): "跨月差异披露需列示状态变动订单原单（如确认转取消）",
    ("reconcile/reconcile.py", "drill_through"): "对账下钻按 doc_no 展示含未确认/红冲状态原单",
    ("targets/service.py", "probe_target_profit_tab_status"): "目标毛利页签探针判断是否有订单数据",
}

_STD_PO_STATUS_ALLOWLIST: dict[tuple[str, str], str] = {
    ("diagnosis/kb_feedback_v3.py", "collect_tenant_master_terms_db"): "脱敏词典收集全部供应商名",
    ("modules/sanitizer.py", "<module>"): "隐私脱敏词典收集全部采购单号与供应商",
    ("ontology/links.py", "_eval_party_rule"): "主体规则发现扫全量供应商名称",
    ("ontology/links.py", "discover_link_candidates"): "主体发现扫全量供应商名称",
}


def _scan_sql_calls_missing_guard(table_name: str, required_token: str) -> set[tuple[str, str]]:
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
    stale = sorted(set(_STD_RETURNS_STATUS_ALLOWLIST) - actual)
    assert not stale, (
        "请从 _STD_RETURNS_STATUS_ALLOWLIST 移除已补齐过滤的陈旧豁免项：\n"
        + "\n".join(f"  - {rel} :: {fn}" for rel, fn in stale)
    )


def test_sql_std_sales_orders_requires_order_status_or_allowlist() -> None:
    actual = _scan_sql_calls_missing_guard("std_sales_orders", "order_status")
    unexpected = sorted(actual - set(_STD_SALES_ORDER_STATUS_ALLOWLIST))
    assert not unexpected, (
        "检测到查询引用 std_sales_orders 却未过滤 order_status（应加 order_status = 'confirmed'，"
        "或登记至 _STD_SALES_ORDER_STATUS_ALLOWLIST）：\n"
        + "\n".join(f"  - {rel} :: {fn}" for rel, fn in unexpected)
    )
    stale = sorted(set(_STD_SALES_ORDER_STATUS_ALLOWLIST) - actual)
    assert not stale, "请从 _STD_SALES_ORDER_STATUS_ALLOWLIST 移除陈旧豁免项：\n" + "\n".join(
        f"  - {rel} :: {fn}" for rel, fn in stale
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
    mig = REPO_ROOT / "migrations" / "versions" / "0031_warehouse_damaged_not_sellable_guard.py"
    assert mig.is_file()
    txt = mig.read_text(encoding="utf-8")
    assert "ck_std_warehouses_damaged_not_sellable" in txt
    assert "NOT VALID" in txt
    assert "VALIDATE CONSTRAINT" in txt
