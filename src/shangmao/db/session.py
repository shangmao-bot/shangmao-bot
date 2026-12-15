"""带行级安全上下文的会话。

所有业务取数必须经由 rls_session：它在同一个事务里写入四个会话参数，
PostgreSQL 的行级安全策略据此过滤，会话结束时自动失效。

    app.tenant_id  租户
    app.user_id    提问人的外部用户标识（企微 UserId 等）
    app.role       业务角色：boss / finance / ops / scm / admin / sales
    role           库内组角色：smb_staff（可见全部列）或 smb_sales（按列授权）

身份只来自服务端已认证的绑定关系，绝不取自用户输入或模型输出。
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from shangmao.db.engine import app_engine, owner_engine

_DEFAULT_READONLY_TIMEOUT_MS = 10_000


def default_http_query_timeout_ms() -> int:
    """只读取数会话默认 PostgreSQL statement_timeout（毫秒，默认 10s，防拖垮同步线程池）。"""
    raw = (os.getenv("SMB_QUERY_STATEMENT_TIMEOUT_MS") or "").strip()
    if not raw:
        return _DEFAULT_READONLY_TIMEOUT_MS
    try:
        val = int(raw)
    except ValueError:
        return _DEFAULT_READONLY_TIMEOUT_MS
    return max(2_000, min(val, 60_000))

STAFF_ROLES = ("boss", "finance", "ops", "scm", "admin")
SALES_ROLE = "sales"
DB_ROLE_STAFF = "smb_staff"
DB_ROLE_SALES = "smb_sales"

# 租户标识保持严格 ASCII/Unicode 标识集；用户/业务员标识允许真实 ERP 姓名中的
# 中英文括号、斜杠与内部单空格（SQL 侧全程使用 set_config 绑定参数，仍禁控制符/多空格/注入符）。
_TENANT_IDENTIFIER = re.compile(r"^[\w.:@-]{1,64}$", re.UNICODE)
_USER_IDENTIFIER = re.compile(
    r"^(?!.*\s{2})(?!.*\.\.)(?!/)(?!.*/$)[\w.:@/()（）-]"
    r"(?:[\w.:@/()（） -]{0,62}[\w.:@/()（）-])?$",
    re.UNICODE,
)
_IDENTIFIER = _USER_IDENTIFIER

_SET_APP_CONTEXT = text(
    "SELECT set_config('app.tenant_id', :tenant_id, true),"
    " set_config('app.user_id', :user_id, true),"
    " set_config('app.role', :role, true)"
)
_SET_DB_ROLE = text("SELECT set_config('role', :db_role, true)")


def db_role_for(role: str) -> str:
    """业务角色映射到库内组角色。未知角色直接拒绝，不放行。"""
    if role in STAFF_ROLES:
        return DB_ROLE_STAFF
    if role == SALES_ROLE:
        return DB_ROLE_SALES
    raise ValueError(f"未知业务角色: {role!r}")


def _check_identifier(value: str, name: str) -> str:
    if not isinstance(value, str) or any(ch in value for ch in ("\r", "\n", "\t")):
        raise ValueError(f"{name} 含非法字符")
    pat = _TENANT_IDENTIFIER if name == "tenant_id" else _USER_IDENTIFIER
    if not pat.fullmatch(value):
        raise ValueError(f"{name} 含非法字符")
    return value


@contextmanager
def rls_session(
    tenant_id: str,
    user_id: str,
    role: str,
    *,
    engine: Engine | None = None,
    read_only: bool = False,
    statement_timeout_ms: int | None = None,
    idle_in_transaction_timeout_ms: int | None = None,
) -> Iterator[Session]:
    """打开一个带行级安全上下文的会话。正常退出时提交，异常时回滚。"""
    _check_identifier(tenant_id, "tenant_id")
    _check_identifier(user_id, "user_id")
    db_role = db_role_for(role)
    session = Session(engine if engine is not None else app_engine())
    try:
        if read_only:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            session.info["_smb_ro_cache_key"] = (tenant_id, user_id, role)
        if statement_timeout_ms is not None and statement_timeout_ms > 0:
            session.execute(
                text("SELECT set_config('statement_timeout', :ms, true)"),
                {"ms": f"{int(statement_timeout_ms)}ms"},
            )
        if idle_in_transaction_timeout_ms is not None and idle_in_transaction_timeout_ms > 0:
            session.execute(
                text("SELECT set_config('idle_in_transaction_session_timeout', :ms, true)"),
                {"ms": f"{int(idle_in_transaction_timeout_ms)}ms"},
            )
        session.execute(
            _SET_APP_CONTEXT, {"tenant_id": tenant_id, "user_id": user_id, "role": role}
        )
        session.execute(text("SELECT set_config('jit', 'off', true)"))
        session.execute(_SET_DB_ROLE, {"db_role": db_role})
        # 参数是事务内的，必须确认库内身份确实切换成功，否则后面的取数不可信。
        if session.scalar(text("SELECT current_user")) != db_role:
            raise RuntimeError(f"库内角色切换失败，期望 {db_role}")
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def http_readonly_rls_session(
    tenant_id: str,
    user_id: str,
    role: str,
    *,
    engine: Engine | None = None,
    statement_timeout_ms: int | None = None,
    idle_in_transaction_timeout_ms: int = 30_000,
) -> Iterator[Session]:
    """HTTP 只读专用 RLS 会话：强制只读 + 默认 10s statement_timeout（不影响离线/定时任务）。"""
    eff_ms = (
        default_http_query_timeout_ms()
        if statement_timeout_ms is None
        else statement_timeout_ms
    )
    with rls_session(
        tenant_id,
        user_id,
        role,
        engine=engine,
        read_only=True,
        statement_timeout_ms=eff_ms,
        idle_in_transaction_timeout_ms=idle_in_transaction_timeout_ms,
    ) as session:
        yield session


@contextmanager
def system_session(*, engine: Engine | None = None) -> Iterator[Session]:
    """系统级上下文：仅用于身份绑定解析等无租户中立表。

    业务数据一律走 rls_session；这里只设库内角色，不设租户。
    """
    session = Session(engine if engine is not None else app_engine())
    try:
        session.execute(_SET_DB_ROLE, {"db_role": DB_ROLE_STAFF})
        if session.scalar(text("SELECT current_user")) != DB_ROLE_STAFF:
            raise RuntimeError("库内角色切换失败")
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def owner_session(*, engine: Engine | None = None) -> Iterator[Session]:
    """表所有者会话，不受行级安全约束。只用于迁移、对账修复和测试造数。"""
    session = Session(engine if engine is not None else owner_engine())
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
