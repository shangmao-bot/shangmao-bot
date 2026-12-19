"""引擎工厂。"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from sqlalchemy import Engine, create_engine

from shangmao.config import Settings


def make_engine(url: str) -> Engine:
    connect_args: dict[str, Any] = {}
    if "psycopg" in url:
        # 禁用 psycopg3 自动服务端 prepared statement，避免连接池第 11 次执行切换到慢 generic plan
        connect_args["prepare_threshold"] = None
    return create_engine(url, pool_pre_ping=True, connect_args=connect_args)


@lru_cache(maxsize=1)
def app_engine() -> Engine:
    """应用连接：smb_app，不是表所有者，不能绕过行级安全。"""
    return make_engine(Settings().database_url)


@lru_cache(maxsize=1)
def owner_engine() -> Engine:
    """表所有者连接。只用于迁移、对账修复、测试造数，请求路径禁止使用。"""
    return make_engine(Settings().migration_database_url)
