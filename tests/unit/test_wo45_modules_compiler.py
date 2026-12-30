"""WO-45 单元测试：6 道编译门禁、四档敏感度、多岗位扫雷、目录完整性与迁移单头校验。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from shangmao.api.cockpit_auth import contains_sensitive_keys, contains_sensitive_sales_keys
from shangmao.api.cockpit_queries import _SALES_READABLE_TABLES, _TABLE_AFFECTED_TABS
from shangmao.modules.catalog import DATASET_CATALOG, list_datasets_for_role
from shangmao.modules.compiler import ModuleCompileError, compile_module_spec
from shangmao.modules.sensitivity import ScopeSemantics, Sensitivity, roles_satisfying
from shangmao.modules.spec import MAX_WIDGETS_PER_MODULE, is_valid_slug

pytestmark = pytest.mark.unit


def _golden_public_spec() -> dict[str, Any]:
    """V0.2 金样 ModuleSpec：应通过全部 6 道门禁。"""
    return {
        "schema_version": "1.0",
        "title": "重点门店风险与热销商品巡检",
        "subtitle": "快速查看沉默流失门店预警、热销 ABC 贡献与日销趋势",
        "icon": "activity",
        "menu_group": "custom",
        "pinned": False,
        "default_filters": {"preset": "30d", "enabled": ["period", "dim", "category"]},
        "sections": [
            {
                "id": "sec_kpi",
                "title": "经营核心指标",
                "widgets": [
                    {
                        "id": "w_sales_kpi",
                        "widget_type": "kpi_strip",
                        "title": "本期净销与铺货概况",
                        "dataset_id": "sales.kpi_summary",
                        "params": {},
                        "layout": {"pc_cols": 12, "mobile_priority": 1},
                    }
                ],
            },
            {
                "id": "sec_detail",
                "title": "门店预警与热销贡献",
                "widgets": [
                    {
                        "id": "w_warn_stores",
                        "widget_type": "data_table",
                        "title": "沉默与流失预警门店",
                        "dataset_id": "stores.warning_list",
                        "params": {"limit": 20},
                        "layout": {"pc_cols": 6, "mobile_priority": 2, "mobile_default_rows": 8},
                    },
                    {
                        "id": "w_pareto",
                        "widget_type": "pareto",
                        "title": "热销商品帕累托 ABC 贡献",
                        "dataset_id": "products.pareto_abc",
                        "params": {"limit": 15},
                        "layout": {"pc_cols": 6, "mobile_priority": 3},
                    },
                ],
            },
        ],
    }


def test_golden_spec_passes_all_gates_and_computes_effective_roles() -> None:
    plan = compile_module_spec(
        _golden_public_spec(),
        actor_role="boss",
        visibility_scope="role_shared",
        requested_roles=["boss", "ops", "sales"],
    )
    assert "sales" in plan.compiled_effective_roles
    assert set(plan.resolved_allowed_roles) == {"boss", "ops", "sales"}
    assert any("本人辖区" in n for n in plan.role_diff_notes)


def test_v01_invalid_example_rejected_with_exact_reasons() -> None:
    """红队验收项：V0.1 原文档示例带未知参数/双真源字段，必须被 G1/G2 精确拒绝。"""
    v01_bad_spec = {
        "schema_version": "1.0",
        "slug": "boss-key-churn-margin",  # G1: extra forbidden
        "title": "重点客户流失与毛利预警",
        "visibility": {"scope": "role_shared", "allowed_roles": ["boss"]},  # G1: extra forbidden
        "sections": [
            {
                "id": "sec_1",
                "title": "测试",
                "widgets": [
                    {
                        "id": "w_1",
                        "widget_type": "kpi_strip",
                        "title": "KPI",
                        "dataset_id": "sales.kpi_summary",
                        "params": {"customer_scope": "terminal_only"},
                    }
                ],
            }
        ],
    }
    with pytest.raises(ModuleCompileError) as ei:
        compile_module_spec(v01_bad_spec, actor_role="boss")
    assert any(i.gate == "G1" for i in ei.value.issues)

    # 即使去掉 extra 字段，带非法参数 customer_scope / historical_net_sales_desc 仍被 G2 拒收
    v01_bad_params = {
        "schema_version": "1.0",
        "title": "重点客户流失与毛利预警",
        "sections": [
            {
                "id": "sec_1",
                "title": "测试",
                "widgets": [
                    {
                        "id": "w_1",
                        "widget_type": "kpi_strip",
                        "title": "KPI",
                        "dataset_id": "sales.kpi_summary",
                        "params": {"customer_scope": "terminal_only"},
                    },
                    {
                        "id": "w_2",
                        "widget_type": "data_table",
                        "title": "复购超期",
                        "dataset_id": "stores.reorder_overdue",
                        "params": {"limit": 20, "sort_by": "historical_net_sales_desc"},
                    },
                ],
            }
        ],
    }
    with pytest.raises(ModuleCompileError) as ei2:
        compile_module_spec(v01_bad_params, actor_role="boss")
    assert all(i.gate == "G2" and i.code == "INVALID_PARAMS" for i in ei2.value.issues)
    assert len(ei2.value.issues) == 2


def test_gate1_blocks_xss_and_widget_budget_overflow() -> None:
    bad_xss = _golden_public_spec()
    bad_xss["title"] = "<script>alert(1)</script>"
    with pytest.raises(ModuleCompileError) as ei:
        compile_module_spec(bad_xss, actor_role="boss")
    assert any(i.gate == "G1" for i in ei.value.issues)

    bad_budget = _golden_public_spec()
    bad_budget["sections"] = [
        {
            "id": "sec_over",
            "title": "超限分区",
            "widgets": [
                {
                    "id": f"w_{idx}",
                    "widget_type": "kpi_strip",
                    "title": f"指标{idx}",
                    "dataset_id": "sales.kpi_summary",
                    "params": {},
                }
                for idx in range(MAX_WIDGETS_PER_MODULE + 1)
            ],
        }
    ]
    with pytest.raises(ModuleCompileError) as ei2:
        compile_module_spec(bad_budget, actor_role="boss")
    assert any(i.gate == "G1" for i in ei2.value.issues)


def test_gate2_and_gate3_reject_unknown_dataset_and_incompatible_widget() -> None:
    unknown_ds = _golden_public_spec()
    unknown_ds["sections"][0]["widgets"][0]["dataset_id"] = "v2.nonexistent"
    with pytest.raises(ModuleCompileError) as ei:
        compile_module_spec(unknown_ds, actor_role="boss")
    assert any(i.gate == "G2" and i.code == "UNKNOWN_DATASET" for i in ei.value.issues)

    bad_widget = _golden_public_spec()
    bad_widget["sections"][0]["widgets"][0]["widget_type"] = "scatter_quadrant"
    with pytest.raises(ModuleCompileError) as ei2:
        compile_module_spec(bad_widget, actor_role="boss")
    assert any(i.gate == "G3" and i.code == "INCOMPATIBLE_WIDGET" for i in ei2.value.issues)


def test_gate4_four_tier_clearance_and_role_intersection() -> None:
    """验证四档敏感度：ops/scm/sales 越权选源与老板越权共享全部被 G4 硬拦。"""
    fin_spec = {
        "schema_version": "1.0",
        "title": "毛利与应收专板",
        "sections": [
            {
                "id": "sec_fin",
                "title": "财务",
                "widgets": [
                    {
                        "id": "w_wf",
                        "widget_type": "waterfall",
                        "title": "毛利瀑布",
                        "dataset_id": "finance.margin_waterfall",
                        "params": {},
                    }
                ],
            }
        ],
    }
    # ops 与 scm 不能自选财务毛利
    for role in ("ops", "scm", "sales"):
        with pytest.raises(ModuleCompileError) as ei:
            compile_module_spec(fin_spec, actor_role=role)
        assert any(i.gate == "G4" and i.code == "ACTOR_CLEARANCE_DENIED" for i in ei.value.issues)

    # boss 不能把毛利模块分享给 ops/scm/sales
    for bad_target in (["boss", "ops"], ["boss", "scm"], ["boss", "sales"]):
        with pytest.raises(ModuleCompileError) as ei:
            compile_module_spec(
                fin_spec,
                actor_role="boss",
                visibility_scope="role_shared",
                requested_roles=bad_target,
            )
        assert any(i.gate == "G4" and i.code == "ROLE_EXCEEDS_EFFECTIVE" for i in ei.value.issues)

    # scm 可以看库存估值，ops/sales 不可以
    scm_spec = {
        "schema_version": "1.0",
        "title": "库存估值",
        "sections": [
            {
                "id": "s1",
                "title": "估值",
                "widgets": [
                    {
                        "id": "w1",
                        "widget_type": "kpi_strip",
                        "title": "仓存估值",
                        "dataset_id": "stock.valuation_summary",
                        "params": {},
                    }
                ],
            }
        ],
    }
    plan_scm = compile_module_spec(scm_spec, actor_role="scm")
    assert set(plan_scm.compiled_effective_roles) == {"boss", "admin", "finance", "scm"}
    with pytest.raises(ModuleCompileError):
        compile_module_spec(scm_spec, actor_role="ops")

    # stock.health_alerts 是 TENANT_GLOBAL + STAFF：ops 可以用，sales 禁止用
    stock_health_spec = {
        "schema_version": "1.0",
        "title": "库存健康",
        "sections": [
            {
                "id": "s1",
                "title": "库存",
                "widgets": [
                    {
                        "id": "w1",
                        "widget_type": "data_table",
                        "title": "预警明细",
                        "dataset_id": "stock.health_alerts",
                        "params": {"limit": 20, "status_filter": "alerts_only"},
                    }
                ],
            }
        ],
    }
    plan_ops = compile_module_spec(stock_health_spec, actor_role="ops")
    assert "ops" in plan_ops.compiled_effective_roles
    assert "sales" not in plan_ops.compiled_effective_roles
    with pytest.raises(ModuleCompileError):
        compile_module_spec(
            stock_health_spec,
            actor_role="boss",
            visibility_scope="role_shared",
            requested_roles=["boss", "sales"],
        )


def test_role_sensitive_key_sweeper_covers_all_four_roles() -> None:
    """闭环 P0-2：补充片段对 sales/ops/scm/finance/unknown 精准命中。"""
    sample = {
        "net_sales_cents": 1000,
        "gross_margin_one_pct": 22.5,
        "missing_cost_revenue_cents": 100,
        "balance_cents": 5000,
        "stock_value_cents": 8800,
        "total_po_amount_cents": 4200,
        "quarantine_pending_rows": 3,
    }
    sales_hits = set(contains_sensitive_sales_keys(sample))
    assert {
        "gross_margin_one_pct",
        "missing_cost_revenue_cents",
        "balance_cents",
        "stock_value_cents",
        "total_po_amount_cents",
        "quarantine_pending_rows",
    }.issubset(sales_hits)

    ops_hits = set(contains_sensitive_keys(sample, "ops"))
    assert "stock_value_cents" in ops_hits
    assert "gross_margin_one_pct" in ops_hits
    assert "balance_cents" in ops_hits
    assert "quarantine_pending_rows" not in ops_hits

    scm_hits = set(contains_sensitive_keys(sample, "scm"))
    assert "gross_margin_one_pct" in scm_hits
    assert "balance_cents" in scm_hits
    assert "stock_value_cents" not in scm_hits
    assert "total_po_amount_cents" not in scm_hits

    assert contains_sensitive_keys(sample, "finance") == []
    assert contains_sensitive_keys(sample, "boss") == []
    # 未知岗位 fail-closed
    assert set(contains_sensitive_keys(sample, "ghost_role")) == sales_hits


def test_catalog_integrity_registered_tables_and_role_filtering() -> None:
    """闭环 P1-4：所有数据集 required_tables 必须已登记，防止 table_has_rows 运行期炸错。"""
    registered = set(_TABLE_AFFECTED_TABS) | set(_SALES_READABLE_TABLES)
    assert len(DATASET_CATALOG) >= 15
    for ds_id, ds in DATASET_CATALOG.items():
        assert ds.default_widget in ds.supported_widgets, f"{ds_id} default_widget 不在支持集"
        for tbl in ds.required_tables:
            assert tbl in registered, f"{ds_id} 引用未登记表 {tbl}"
        assert ds.allowed_roles == roles_satisfying(
            ds.required_sensitivities, scope_semantics=ds.scope_semantics
        )

    sales_ids = {d.dataset_id for d in list_datasets_for_role("sales")}
    ops_ids = {d.dataset_id for d in list_datasets_for_role("ops")}
    scm_ids = {d.dataset_id for d in list_datasets_for_role("scm")}
    fin_ids = {d.dataset_id for d in list_datasets_for_role("finance")}
    assert "stock.health_alerts" not in sales_ids
    assert "team.order_taker_ranking" not in sales_ids
    assert "stock.health_alerts" in ops_ids
    assert "stock.valuation_summary" not in ops_ids
    assert "stock.valuation_summary" in scm_ids
    assert "finance.margin_waterfall" not in scm_ids
    assert "finance.margin_waterfall" in fin_ids
    assert "finance.ar_top_balances" in fin_ids

    assert not is_valid_slug("overview")
    assert not is_valid_slug("bootstrap")
    assert is_valid_slug("mod-abc123")


def test_alembic_single_head_and_zero_duplicate_revisions() -> None:
    """闭环 P0-4：强制校验 Alembic 单 head 且全目录无重复 revision = 字符串。"""
    repo_root = Path(__file__).resolve().parents[2]
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"Alembic 必须保持单 head，当前为：{heads}"

    seen: dict[str, Path] = {}
    for py_file in sorted((repo_root / "migrations" / "versions").glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "revision":
                        val = ast.literal_eval(node.value)
                        assert val not in seen, (
                            f"检测到重复 Alembic revision={val!r}："
                            f"{seen[val].name} 与 {py_file.name}"
                        )
                        seen[val] = py_file
    assert "0014" in seen
    assert "m45_cockpit_modules" in seen
    assert Sensitivity.PUBLIC in {Sensitivity.PUBLIC}
    assert ScopeSemantics.TENANT_GLOBAL.value == "tenant_global"
