"""Alembic 迁移环境。

连接地址优先取环境变量 SMB_MIGRATION_DATABASE_URL，否则取应用配置里的表所有者连接。
迁移用表所有者身份执行；应用请求路径永远用 smb_app。
"""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import engine_from_config, pool

config = context.config

_url = os.environ.get("SMB_MIGRATION_DATABASE_URL")
if _url is None:
    from shangmao.config import Settings

    _url = Settings().migration_database_url
config.set_main_option("sqlalchemy.url", _url.replace("%", "%%"))

# 本项目的迁移按名称引用 ORM 元数据建表，不使用 autogenerate。
target_metadata = None


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        from shangmao.db.migrations import check_diverged_alembic_revision

        check_diverged_alembic_revision(connection)
        connection.rollback()
        context.configure(
            connection=connection,
            compare_type=True,
            transaction_per_migration=True,
        )
        context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    raise RuntimeError("本项目只支持在线迁移：迁移依赖 PostgreSQL 的角色、策略和扩展")
else:
    run_migrations_online()
