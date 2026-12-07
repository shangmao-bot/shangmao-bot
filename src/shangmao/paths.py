"""统一包内只读资源路径解析（兼容可编辑源码仓安装与独立 .whl 安装）。

设计原则：
- 在 wheel 安装（site-packages/shangmao/）下，打包随附的 configs_v2/、migrations/、alembic.ini
  与 templates/ 均位于本模块同级目录（shangmao/ 下）；
- 在源码仓可编辑安装（src/shangmao/）下，回退定位至仓库根目录；
- 所有模块统一经本文件解析内置只读资源，严禁再硬编码 `Path(__file__).resolve().parents[3]`。
"""

from __future__ import annotations

import os
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent


def _repo_root_fallback() -> Path:
    env_root = (os.getenv("SHANGMAO_REPO_ROOT") or "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return _PKG_DIR.parents[1]


def v2_configs_dir() -> Path:
    """定位只读 V2 规格根目录（优先 wheel 内置 shangmao/configs_v2，其次源码仓 configs_v2）。"""
    bundled = _PKG_DIR / "configs_v2"
    if bundled.is_dir():
        return bundled
    return _repo_root_fallback() / "configs_v2"


def v2_specs_dir() -> Path:
    return v2_configs_dir() / "specs"


def v2_roles_dir() -> Path:
    return v2_configs_dir() / "roles"


def v2_insight_cards_dir() -> Path:
    return v2_configs_dir() / "insight_cards"


def v2_strategy_cards_dir() -> Path:
    return v2_configs_dir() / "strategy_cards"


def v2_diagnosis_skills_dir() -> Path:
    return v2_configs_dir() / "diagnosis_skills"


def bundled_alembic_paths() -> tuple[Path, Path] | None:
    """若当前为 wheel 安装且随包附带 alembic.ini + migrations/，返回二者路径。"""
    ini_path = _PKG_DIR / "alembic.ini"
    mig_dir = _PKG_DIR / "migrations"
    if ini_path.is_file() and mig_dir.is_dir():
        return ini_path, mig_dir
    return None
