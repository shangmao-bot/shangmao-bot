"""Wave 0 迁移链单头与唯一版本号契约测试（防止分支合并引入迁移号碰撞或双头分叉）。"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

pytestmark = pytest.mark.contract

_REPO_ROOT = Path(__file__).resolve().parents[2]
_VERSIONS_DIR = _REPO_ROOT / "migrations" / "versions"


def _extract_revisions_from_files() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in sorted(_VERSIONS_DIR.glob("*.py")):
        if path.name.startswith("__"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rev_val: str | None = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == "revision"
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)
                    ):
                        rev_val = node.value.value
        assert rev_val is not None, f"迁移文件缺少字符串 revision 声明: {path.name}"
        found.append((path.name, rev_val))
    return found


def test_alembic_revisions_unique_and_single_head() -> None:
    """全仓迁移版本号必须全局唯一，且 Alembic 仅允许存在唯一 head。"""
    revs = _extract_revisions_from_files()
    seen: dict[str, str] = {}
    duplicates: list[str] = []
    for fname, rev in revs:
        if rev in seen:
            duplicates.append(f"{rev}: {seen[rev]} vs {fname}")
        seen[rev] = fname
    assert not duplicates, f"检测到重复 Alembic revision: {duplicates}"

    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_REPO_ROOT / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"Alembic 必须保持单头线性链，当前 heads={heads}"

    rev_map = {r.revision: r for r in script.walk_revisions()}
    assert "0025_diag_flywheel" in rev_map
    assert "0026_company_judgment_kb" in rev_map
    assert "0027_org_process_ontology_v1" in rev_map
    assert "0028_ontology_rls_perf_bridge" in rev_map
    assert "0029_sales_rls_source_cutover" in rev_map
    assert "0030_kb_feedback_export_audit" in rev_map
    assert "0031_warehouse_damaged_guard" in rev_map
    assert "0032_cloud_advisor_and_byok" in rev_map
    assert rev_map["0026_company_judgment_kb"].down_revision == "0025_diag_flywheel"
    assert rev_map["0027_org_process_ontology_v1"].down_revision == "0026_company_judgment_kb"
    assert (
        rev_map["0028_ontology_rls_perf_bridge"].down_revision
        == "0027_org_process_ontology_v1"
    )
    assert (
        rev_map["0029_sales_rls_source_cutover"].down_revision
        == "0028_ontology_rls_perf_bridge"
    )
    assert (
        rev_map["0030_kb_feedback_export_audit"].down_revision
        == "0029_sales_rls_source_cutover"
    )
    assert (
        rev_map["0031_warehouse_damaged_guard"].down_revision
        == "0030_kb_feedback_export_audit"
    )
    assert (
        rev_map["0032_cloud_advisor_and_byok"].down_revision
        == "0031_warehouse_damaged_guard"
    )
    assert "0025_company_judgment_kb" not in rev_map


@pytest.mark.skipif(
    not (_REPO_ROOT / "scripts" / "reconcile_alembic_0026.py").is_file(),
    reason="仅在含内部 0025->0026 对账脚本的研发仓运行",
)
def test_reconcile_alembic_0026_script_dry_run_and_apply(admin_engine) -> None:
    """验证 0025_company_judgment_kb -> 0026_company_judgment_kb 受控对账脚本（测后无损还原）。"""
    spec = importlib.util.spec_from_file_location(
        "reconcile_alembic_0026", _REPO_ROOT / "scripts" / "reconcile_alembic_0026.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules["reconcile_alembic_0026"] = mod
    spec.loader.exec_module(mod)

    with admin_engine.begin() as conn:
        original_ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()

    try:
        # 正常库（非旧 0025_company_judgment_kb）应返回 noop
        noop_res = mod.inspect_and_reconcile(admin_engine, apply=False)
        assert noop_res.status == "noop"

        # 模拟旧分支本地库版本，验证 dry-run -> ready、apply -> reconciled
        with admin_engine.begin() as conn:
            conn.execute(
                text("UPDATE alembic_version SET version_num = '0025_company_judgment_kb'")
            )

        ready_res = mod.inspect_and_reconcile(admin_engine, apply=False)
        assert ready_res.status == "ready"
        assert ready_res.force_rls_ok is True

        applied_res = mod.inspect_and_reconcile(admin_engine, apply=True)
        assert applied_res.status == "reconciled"
        assert applied_res.current_versions == ("0026_company_judgment_kb",)

        with admin_engine.begin() as conn:
            after_ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert after_ver == "0026_company_judgment_kb"
    finally:
        with admin_engine.begin() as conn:
            conn.execute(
                text("UPDATE alembic_version SET version_num = :orig"),
                {"orig": original_ver},
            )
