"""V2-WO-08 沙盘权限与物理只读守卫（对接 param_registry_v2 `sandbox.allowed_roles`）。

L1 平台不可变铁律：
1. 仅限 `boss` 与 `finance` 两个角色进入历史账套试算沙盘（连 `admin`/`ops`/`scm`/`sales` 均禁止）；
2. 进入数据库取数前强制开启 PostgreSQL 内核级事务只读锁 `transaction_read_only = on`，
   从数据库引擎层面物理杜绝任何写回或脏状态；
3. 输出必须永久携带 `[沙盘试算｜未生效｜未写回系统]` 标识并经 Verifier 2.0 强校验。
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

SANDBOX_ALLOWED_ROLES: frozenset[str] = frozenset({"boss", "finance"})
SANDBOX_MANDATORY_BANNER = "[沙盘试算｜未生效｜未写回系统]"


def enforce_sandbox_role(role: str) -> None:
    """L1 沙盘角色锁：仅放行 boss 与 finance。"""
    clean = role.strip() if isinstance(role, str) else ""
    if clean not in SANDBOX_ALLOWED_ROLES:
        raise PermissionError(
            f"历史账套 What-If 试算沙盘受 L1 平台锁限制，仅允许 boss / finance 访问，"
            f"拒绝角色 {role!r}"
        )


def require_sandbox_rls_readonly(session: Session, tenant_id: str) -> tuple[str, str, str]:
    """核验 RLS 上下文、强锁 boss/finance 角色，并开启 PG 内核级事务只读锁。"""
    t_id = tenant_id.strip() if isinstance(tenant_id, str) else ""
    if not t_id:
        raise ValueError("tenant_id 必须为非空字符串")
    row = session.execute(
        text(
            "SELECT current_setting('app.tenant_id', true),"
            "       current_setting('app.role', true),"
            "       current_setting('app.user_id', true)"
        )
    ).one()
    s_tenant = str(row[0] or "").strip()
    s_role = str(row[1] or "").strip()
    s_user = str(row[2] or "").strip()
    if not s_tenant or not s_role or not s_user:
        raise PermissionError(
            "RLS 会话上下文缺失（app.tenant_id / app.role / app.user_id 均须非空）"
        )
    if s_tenant != t_id:
        raise PermissionError(f"租户上下文不匹配：会话 {s_tenant!r} != 入参 {t_id!r}")
    enforce_sandbox_role(s_role)

    # 开启 PostgreSQL 事务级只读锁：后续任意 DML/DDL 均由 PG 内核直接报错拦截
    session.execute(text("SELECT set_config('transaction_read_only', 'on', true)"))
    assert_transaction_read_only(session)
    return s_tenant, s_role, s_user


def assert_transaction_read_only(session: Session) -> None:
    """二次校验 PG 当前事务仍处于只读状态（防中途提交导致只读锁失效）。"""
    ro_state = str(session.scalar(text("SHOW transaction_read_only")) or "").strip().lower()
    if ro_state != "on":
        raise RuntimeError(f"沙盘只读事务锁未处于激活态：transaction_read_only={ro_state!r}")
