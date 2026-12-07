"""架构依赖方向棘轮测试（Phase 1 Guardrail）。

防止非 `api/` 领域/基础设施子包继续新增反向依赖 `shangmao.api.*`：
- 已清零的 `diagnosis`、`updater` 绝不允许重新引入 `shangmao.api` 依赖；
- 剩余历史债（`im`/`mcp_server`/`modules`/`ontology`）钉死在只减不增白名单中，
  任何新增反向依赖都会在单测阶段直接红灯拦截；
- 同时验证 `shangmao.ontology.pack_resolver` 可独立无循环导入。
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PKG_ROOT = REPO_ROOT / "src" / "shangmao"
pytestmark = pytest.mark.unit

# 只减不增（shrink-only）历史反向依赖白名单；每完成一次按需迁移应同步删减此表。
_ALLOWED_LEGACY_API_IMPORTS: frozenset[tuple[str, str]] = frozenset(
    {
        ("im/webhooks.py", "shangmao.api.alert_radar"),
        ("im/webhooks.py", "shangmao.api.cockpit_auth"),
        ("im/webhooks.py", "shangmao.api.cockpit_queries"),
        ("mcp_server/tools.py", "shangmao.api.cockpit_auth"),
        ("mcp_server/tools.py", "shangmao.api.cockpit_queries"),
        ("mcp_server/tools.py", "shangmao.api.cockpit_queries_l23"),
        ("modules/catalog.py", "shangmao.api.cockpit_auth"),
        ("modules/catalog.py", "shangmao.api.cockpit_schemas"),
        ("modules/compiler.py", "shangmao.api.cockpit_auth"),
        ("modules/compiler.py", "shangmao.api.cockpit_queries"),
        ("modules/compiler.py", "shangmao.api.cockpit_schemas"),
        ("modules/composer.py", "shangmao.api.cockpit_auth"),
        ("modules/composer.py", "shangmao.api.cockpit_queries"),
        ("modules/composer.py", "shangmao.api.cockpit_schemas"),
        ("modules/envelope_cache.py", "shangmao.api.cockpit_auth"),
        ("modules/envelope_cache.py", "shangmao.api.cockpit_queries"),
        ("modules/envelope_cache.py", "shangmao.api.cockpit_queries_l23"),
        ("modules/envelope_cache.py", "shangmao.api.cockpit_schemas"),
        ("modules/routes.py", "shangmao.api.cockpit_auth"),
        ("modules/routes.py", "shangmao.api.cockpit_queries"),
        ("modules/routes.py", "shangmao.api.cockpit_schemas"),
        ("modules/spec.py", "shangmao.api.cockpit_schemas"),
        ("ontology/action_registry.py", "shangmao.api.alert_radar"),
        ("ontology/action_registry.py", "shangmao.api.cockpit_auth"),
        ("ontology/action_registry.py", "shangmao.api.cockpit_queries"),
    }
)


def _scan_non_api_imports_into_api() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted(PKG_ROOT.rglob("*.py")):
        rel = path.relative_to(PKG_ROOT).as_posix()
        # api/ 自身及 CLI 顶层服务启动入口允许引用 shangmao.api.app
        if rel.startswith("api/") or rel in ("cli.py", "cli_cmds/runtime_ops.py"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("shangmao.api"):
                    found.add((rel, node.module))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("shangmao.api"):
                        found.add((rel, alias.name))
    return found


def test_no_new_reverse_imports_into_shangmao_api() -> None:
    actual = _scan_non_api_imports_into_api()
    new_violations = sorted(actual - _ALLOWED_LEGACY_API_IMPORTS)
    assert not new_violations, (
        "检测到新增非 api 子包反向依赖 shangmao.api（请改引 shangmao.auth.viewer "
        "或将共享逻辑下沉出 api/）：\n"
        + "\n".join(f"  - {src} -> {dst}" for src, dst in new_violations)
    )
    # 已彻底解耦的 diagnosis / updater / cli_cmds(非 runtime_ops) 不允许反向依赖 shangmao.api
    for forbidden_pkg in ("diagnosis/", "updater/", "cli_cmds/"):
        assert not any(src.startswith(forbidden_pkg) for src, _ in actual)

    # cli_cmds 子包严禁反向导入 shangmao.cli（防止命令行层出现循环依赖）
    for path in sorted((PKG_ROOT / "cli_cmds").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "shangmao.cli":
                raise AssertionError(f"{path.name} 不得反向导入 shangmao.cli")

    # cockpit_queries 拆分后的子模块严禁反向导入门面 shangmao.api.cockpit_queries
    for name in (
        "cockpit_queries_core.py",
        "cockpit_queries_overview.py",
        "cockpit_queries_ops.py",
        "cockpit_queries_merch.py",
    ):
        tree = ast.parse((PKG_ROOT / "api" / name).read_text(encoding="utf-8"), filename=name)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "shangmao.api.cockpit_queries":
                raise AssertionError(f"api/{name} 不得反向导入门面 shangmao.api.cockpit_queries")

    # connectors/adapters/_common.py 严禁反向依赖任何厂商专属适配文件
    common_tree = ast.parse(
        (PKG_ROOT / "connectors" / "adapters" / "_common.py").read_text(encoding="utf-8"),
        filename="_common.py",
    )
    for node in ast.walk(common_tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("shangmao.connectors.adapters.")
            and not node.module.endswith("._common")
        ):
            raise AssertionError(f"_common.py 不得依赖厂商适配器模块: {node.module}")


def test_pack_resolver_standalone_import_has_no_circular_import() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", "import shangmao.ontology.pack_resolver"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_no_hardcoded_parents3_configs_v2_or_duplicate_dead_config_io() -> None:
    # 严禁在 src/shangmao 中回潮 parents[3] / "configs_v2" 硬编码
    for path in sorted(PKG_ROOT.rglob("*.py")):
        txt = path.read_text(encoding="utf-8")
        assert 'parents[3] / "configs_v2"' not in txt, f"{path} 硬编码 parents[3]/configs_v2"
        assert 'parents[2] / "configs_v2"' not in txt, f"{path} 硬编码 parents[2]/configs_v2"

    # 已删除的 8 份零调用重复 config_io.py 不可回潮
    config_ios = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in (REPO_ROOT / "fetchers").rglob("config_io.py")
    )
    assert config_ios == ["fetchers/yifenxiao/config_io.py"]
