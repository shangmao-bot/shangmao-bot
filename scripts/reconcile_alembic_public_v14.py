#!/usr/bin/env python3
"""受控 Alembic 对账桥接脚本：将公开版 v1.4.x 迁移链平滑桥接至主线迁移链。

背景：
公开版 v1.4.0 / v1.4.1 的迁移链为 `0022 -> 0023_v21_sched -> 0024_diag_flywheel`
（不含内部主线 `0023_v22_geo_and_opportunities.py` 的 5 张地理与机会表），
而主线迁移链为 `0022 -> 0023 -> 0024 -> 0025_diag_flywheel -> 0026+`；
其中 `0023_v21_sched` 与主线 `0024`、`0024_diag_flywheel` 与 `0025_diag_flywheel` 的 DDL 等价。

设计原则：
1. 默认只读预检（dry-run），不修改任何表结构或版本记录；仅显式传入 `--apply` 时执行原子桥接；
2. 仅当 `alembic_version` 为单行 `0023_v21_sched` 或 `0024_diag_flywheel`，且对应函数/表及
   `FORCE ROW LEVEL SECURITY` 全部核验完整时放行；
3. 若缺少主线 `0023` 的 5 张表，在 `--apply` 同一事务内直接执行 `0023_v22_geo_and_opportunities.py`
   的建表与 FORCE RLS SQL 并二次核验；若缺部分表（1～4 张）或未知版本，直接拒止，绝不盲改。
"""

from __future__ import annotations

import argparse
import importlib.util
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

PUBLIC_V14_REVISION_MAP: dict[str, str] = {
    "0023_v21_sched": "0024",
    "0024_diag_flywheel": "0025_diag_flywheel",
}

V21_SCHED_FUNCTIONS: tuple[str, ...] = (
    "fn_scheduler_list_active_webhook_tenants",
    "fn_setup_detect_sole_data_tenant",
)

FLYWHEEL_TABLES: tuple[str, ...] = (
    "diag_snapshots",
    "diag_feedbacks",
    "diag_backtest_runs",
    "diag_learning_proposals",
    "diag_skill_policy_versions",
)

V22_0023_TABLES: tuple[str, ...] = (
    "geo_grid_priors",
    "mkt_prospect_outlets",
    "sales_opportunity_snapshots",
    "opportunity_dismissals",
    "sys_remote_brain_config",
)


@dataclass(frozen=True)
class PublicV14ReconcileResult:
    status: str  # "noop" | "ready" | "reconciled" | "blocked"
    current_versions: tuple[str, ...]
    target_version: str | None
    needs_0023_ddl: bool
    missing_v21_objects: tuple[str, ...]
    missing_flywheel_tables: tuple[str, ...]
    force_rls_ok: bool
    message: str


def _load_0023_upgrade_sql(repo_root: Path | None = None) -> str:
    root = repo_root or Path(__file__).resolve().parents[1]
    mig_path = root / "migrations" / "versions" / "0023_v22_geo_and_opportunities.py"
    if not mig_path.is_file():
        raise FileNotFoundError(f"未找到主线 0023 迁移文件: {mig_path}")
    spec = importlib.util.spec_from_file_location("_smb_mig_0023_v22", mig_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载迁移模块: {mig_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sql = getattr(mod, "_UPGRADE_SQL", None)
    if not isinstance(sql, str) or not sql.strip():
        raise RuntimeError(f"0023 迁移模块缺少有效 _UPGRADE_SQL: {mig_path}")
    return sql


def _check_tables_and_force_rls(
    conn: Any, table_names: tuple[str, ...]
) -> tuple[tuple[str, ...], bool]:
    rows = conn.execute(
        text(
            "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity"
            " FROM pg_class c"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = 'public'"
            "   AND c.relkind = 'r'"
            "   AND c.relname = ANY(:names)"
        ),
        {"names": list(table_names)},
    ).all()
    by_name = {str(r[0]): (bool(r[1]), bool(r[2])) for r in rows}
    missing = tuple(t for t in table_names if t not in by_name)
    rls_ok = (not missing) and all(by_name[t][0] and by_name[t][1] for t in table_names)
    return missing, rls_ok


def inspect_and_reconcile_public_v14(
    engine: Engine,
    *,
    apply: bool = False,
    repo_root: Path | None = None,
) -> PublicV14ReconcileResult:
    """检查公开版 v1.4.x 迁移链并按需原子桥接至主线版本。"""
    with engine.begin() as conn:
        return _inspect_and_reconcile_conn(conn, apply=apply, repo_root=repo_root)


def _inspect_and_reconcile_conn(
    conn: Any,
    *,
    apply: bool = False,
    repo_root: Path | None = None,
) -> PublicV14ReconcileResult:
    has_version_table = bool(
        conn.execute(
            text("SELECT to_regclass('public.alembic_version') IS NOT NULL")
        ).scalar_one()
    )
    if not has_version_table:
        return PublicV14ReconcileResult(
            status="noop",
            current_versions=(),
            target_version=None,
            needs_0023_ddl=False,
            missing_v21_objects=(),
            missing_flywheel_tables=(),
            force_rls_ok=False,
            message=(
                "目标库尚无 alembic_version 表（空库），无需桥接，"
                "可直接执行 smb db upgrade 或 alembic upgrade head。"
            ),
        )

    versions = tuple(
        str(r[0])
        for r in conn.execute(
            text("SELECT version_num FROM alembic_version ORDER BY version_num")
        ).all()
    )
    if len(versions) != 1:
        return PublicV14ReconcileResult(
            status="blocked",
            current_versions=versions,
            target_version=None,
            needs_0023_ddl=False,
            missing_v21_objects=(),
            missing_flywheel_tables=(),
            force_rls_ok=False,
            message=(
                f"检测到异常 alembic_version 行数（{list(versions)}），"
                "已拒止自动桥接，请先人工核对迁移头。"
            ),
        )

    current_rev = versions[0]
    target_rev = PUBLIC_V14_REVISION_MAP.get(current_rev)
    if target_rev is None:
        return PublicV14ReconcileResult(
            status="noop",
            current_versions=versions,
            target_version=None,
            needs_0023_ddl=False,
            missing_v21_objects=(),
            missing_flywheel_tables=(),
            force_rls_ok=True,
            message=(
                f"当前 alembic_version={current_rev!r}，非公开版 v1.4.x 版本"
                f"（{sorted(PUBLIC_V14_REVISION_MAP)}），无需执行 v1.4 桥接。"
            ),
        )

    # 1) 校验 0023_v21_sched 对应函数是否齐备
    present_fns = {
        str(r[0])
        for r in conn.execute(
            text(
                "SELECT p.proname"
                " FROM pg_proc p"
                " JOIN pg_namespace n ON n.oid = p.pronamespace"
                " WHERE n.nspname = 'public'"
                "   AND p.proname = ANY(:fns)"
            ),
            {"fns": list(V21_SCHED_FUNCTIONS)},
        ).all()
    }
    missing_v21 = tuple(f for f in V21_SCHED_FUNCTIONS if f not in present_fns)

    # 2) 若为 0024_diag_flywheel，校验 5 张飞轮表与 FORCE RLS 是否齐备
    missing_fw: tuple[str, ...] = ()
    fw_rls_ok = True
    if current_rev == "0024_diag_flywheel":
        missing_fw, fw_rls_ok = _check_tables_and_force_rls(conn, FLYWHEEL_TABLES)

    # 3) 检查主线 0023 的 5 张地理/机会表状态（必须全缺或全在且 FORCE RLS 完整）
    missing_0023, rls_0023_ok = _check_tables_and_force_rls(conn, V22_0023_TABLES)
    if len(missing_0023) == len(V22_0023_TABLES):
        needs_0023_ddl = True
        partial_0023 = False
    elif len(missing_0023) == 0:
        needs_0023_ddl = False
        partial_0023 = not rls_0023_ok
    else:
        needs_0023_ddl = False
        partial_0023 = True

    if missing_v21 or missing_fw or not fw_rls_ok or partial_0023:
        return PublicV14ReconcileResult(
            status="blocked",
            current_versions=versions,
            target_version=target_rev,
            needs_0023_ddl=needs_0023_ddl,
            missing_v21_objects=missing_v21,
            missing_flywheel_tables=missing_fw,
            force_rls_ok=(fw_rls_ok and (needs_0023_ddl or rls_0023_ok)),
            message=(
                f"检测到公开版 {current_rev}，但库内对象或 FORCE RLS 不完整"
                f"（missing_v21={list(missing_v21)}, missing_flywheel={list(missing_fw)}, "
                f"partial_0023={partial_0023}），已拒止自动桥接，请先人工核对。"
            ),
        )

    if not apply:
        ddl_hint = "并补建主线 0023 的 5 张 FORCE RLS 表" if needs_0023_ddl else "无需补建 0023 表"
        return PublicV14ReconcileResult(
            status="ready",
            current_versions=versions,
            target_version=target_rev,
            needs_0023_ddl=needs_0023_ddl,
            missing_v21_objects=(),
            missing_flywheel_tables=(),
            force_rls_ok=True,
            message=(
                f"预检通过：可安全将 alembic_version 从 {current_rev} 桥接为 {target_rev}"
                f"（{ddl_hint}）。请加 --apply 执行正式桥接。"
            ),
        )

    # --apply: 原子补建 0023（若缺）并更新 alembic_version
    if needs_0023_ddl:
        sql_0023 = _load_0023_upgrade_sql(repo_root=repo_root)
        conn.execute(text(sql_0023))
        post_missing, post_rls_ok = _check_tables_and_force_rls(conn, V22_0023_TABLES)
        if post_missing or not post_rls_ok:
            raise RuntimeError(
                f"0023 补建后二次核验失败: missing={post_missing}, force_rls_ok={post_rls_ok}"
            )

    upd = conn.execute(
        text("UPDATE alembic_version SET version_num = :new_rev WHERE version_num = :old_rev"),
        {"new_rev": target_rev, "old_rev": current_rev},
    )
    if upd.rowcount != 1:
        raise RuntimeError(
            f"alembic_version 更新行数异常（预期 1，实际 {upd.rowcount}），事务已回滚。"
        )
    return PublicV14ReconcileResult(
        status="reconciled",
        current_versions=(target_rev,),
        target_version=target_rev,
        needs_0023_ddl=needs_0023_ddl,
        missing_v21_objects=(),
        missing_flywheel_tables=(),
        force_rls_ok=True,
        message=(
            f"已完成桥接：alembic_version 已更新为 {target_rev}"
            f"{'（已补建主线 0023 的 5 张 FORCE RLS 表）' if needs_0023_ddl else ''}，"
            "现在可执行 `smb db upgrade` 或 `alembic upgrade head`。"
        ),
    )


def _resolve_migration_url(cli_url: str | None) -> str:
    if cli_url and cli_url.strip():
        return cli_url.strip()
    env_url = os.environ.get("SMB_MIGRATION_DATABASE_URL")
    if env_url and env_url.strip():
        return env_url.strip()
    from shangmao.instance_env import load_instance_runtime_env

    load_instance_runtime_env()
    env_url = os.environ.get("SMB_MIGRATION_DATABASE_URL")
    if env_url and env_url.strip():
        return env_url.strip()
    from shangmao.config import Settings

    return Settings().migration_database_url


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="公开版 v1.4.x 迁移链桥接工具（默认只读预检，加 --apply 执行）"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="确认执行正式桥接（未传时仅只读预检）",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="可选：显式指定表所有者连接串（默认读取 SMB_MIGRATION_DATABASE_URL 或 Settings）",
    )
    args = parser.parse_args(argv)
    url = _resolve_migration_url(args.database_url)
    engine = create_engine(url, pool_pre_ping=True)
    try:
        res = inspect_and_reconcile_public_v14(engine, apply=bool(args.apply))
    finally:
        engine.dispose()

    print(f"[{res.status.upper()}] {res.message}")
    if res.status == "blocked":
        return 2
    if res.status == "ready" and not args.apply:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
