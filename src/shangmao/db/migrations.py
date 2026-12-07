"""跨工作目录安全的 Alembic 迁移定位与执行辅助（V21-WO-15）。"""

from __future__ import annotations

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import Connection

_KNOWN_PUBLIC_V14_REVISIONS = frozenset({"0023_v21_sched", "0024_diag_flywheel"})
_KNOWN_LEGACY_0025_KB_REVISION = "0025_company_judgment_kb"


def check_diverged_alembic_revision(connection: Connection) -> None:
    """在执行 Alembic 迁移前探测已知历史/公开版分叉版本，给出可执行的对账指引。"""
    has_table = bool(
        connection.execute(
            text("SELECT to_regclass('public.alembic_version') IS NOT NULL")
        ).scalar()
    )
    if not has_table:
        return
    versions = [
        str(r[0])
        for r in connection.execute(
            text("SELECT version_num FROM alembic_version ORDER BY version_num")
        ).all()
    ]
    v14_hits = [v for v in versions if v in _KNOWN_PUBLIC_V14_REVISIONS]
    if v14_hits:
        raise RuntimeError(
            f"检测到公开版 v1.4.x 迁移链版本 {v14_hits}，无法直接跳过桥接升级。"
            "请先运行预检与桥接脚本：\n"
            "  python scripts/reconcile_alembic_public_v14.py\n"
            "  python scripts/reconcile_alembic_public_v14.py --apply\n"
            "桥接完成后再执行 `smb db upgrade`（或 `alembic upgrade head`）。"
        )
    if _KNOWN_LEGACY_0025_KB_REVISION in versions:
        raise RuntimeError(
            f"检测到旧分支迁移版本 {_KNOWN_LEGACY_0025_KB_REVISION!r}。"
            "请先运行对账脚本：`python scripts/reconcile_alembic_0026.py --apply`，"
            "然后再执行 `smb db upgrade`（或 `alembic upgrade head`）。"
        )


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
    """定位 alembic.ini 与 migrations/ 目录，兼容 wheel 安装与任意 cwd 源码执行。"""
    from shangmao.paths import bundled_alembic_paths

    bundled = bundled_alembic_paths()
    if bundled is not None:
        return bundled
    for root in _candidate_roots():
        ini_path = root / "alembic.ini"
        mig_dir = root / "migrations"
        if ini_path.is_file() and mig_dir.is_dir():
            return ini_path, mig_dir
    raise FileNotFoundError(
        "未找到 alembic.ini 与 migrations/ 目录；"
        "请在啄客AI仓库内执行或设置 SHANGMAO_REPO_ROOT"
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
