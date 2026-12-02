"""跨工作目录安全的 Alembic 迁移定位与执行辅助（V21-WO-15）。"""

from __future__ import annotations

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory


def _candidate_roots() -> list[Path]:
    roots: list[Path] = []
    env_root = os.getenv("SHANGMAO_REPO_ROOT", "").strip()
    if env_root:
        roots.append(Path(env_root).expanduser().resolve())
    cwd = Path.cwd().resolve()
    roots.append(cwd)
    for parent in list(cwd.parents)[:4]:
        roots.append(parent)
    # 源码/可编辑安装下 src/shangmao/db/migrations.py 的上三级即为仓库根目录
    pkg_root = Path(__file__).resolve().parents[3]
    if pkg_root not in roots:
        roots.append(pkg_root)
    return roots


def find_alembic_paths() -> tuple[Path, Path]:
    """定位 alembic.ini 与 migrations/ 目录，不依赖当前工作目录。"""
    for root in _candidate_roots():
        ini_path = root / "alembic.ini"
        mig_dir = root / "migrations"
        if ini_path.is_file() and mig_dir.is_dir():
            return ini_path, mig_dir
    raise FileNotFoundError(
        "未找到 alembic.ini 与 migrations/ 目录；"
        "请在经销商AI参谋仓库内执行或设置 SHANGMAO_REPO_ROOT"
    )


def build_alembic_config() -> Config:
    """构建带绝对 script_location 的 Alembic Config，确保任意 cwd 下可执行。"""
    ini_path, mig_dir = find_alembic_paths()
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(mig_dir.resolve()))
    src_dir = ini_path.parent / "src"
    if src_dir.is_dir():
        cfg.set_main_option("prepend_sys_path", str(src_dir.resolve()))
    return cfg


def get_head_revision() -> str | None:
    """返回当前代码库 Alembic 迁移头版本。"""
    return ScriptDirectory.from_config(build_alembic_config()).get_current_head()


def upgrade_database(revision: str = "head") -> str | None:
    """将数据库迁移升级至目标版本（默认 head），并返回头版本号。"""
    cfg = build_alembic_config()
    command.upgrade(cfg, revision)
    return ScriptDirectory.from_config(cfg).get_current_head()
