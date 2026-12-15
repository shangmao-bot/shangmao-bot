"""测试夹具。

约定：
- 测试库默认 shangmao_test，由夹具自动建库、装扩展、跑迁移；SMB_TEST_DB 可换成别的库名。
- 每个测试用独立的租户（t- 加随机串），互不干扰；整个会话开始和结束时清库。
- 造数用表所有者连接（admin_engine），业务取数一律走 as_role（smb_app，受行级安全约束）。
- 只用合成数据，不读任何客户导出表、快照或凭据。
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from shangmao.db.session import rls_session

_ROOT = Path(__file__).resolve().parents[1]

_PG_HOST = os.environ.get("SMB_PG_HOST", "127.0.0.1")
_PG_PORT = os.environ.get("SMB_PG_PORT", "5433")
# 本机开发容器的默认口令，可用环境变量覆盖；不是任何生产凭据。
_SUPER_PASSWORD = os.environ.get("SMB_PG_SUPER_PASSWORD", "shangmao_local_dev")
_APP_PASSWORD = os.environ.get("SMB_PG_APP_PASSWORD", "smb_app_local_dev")
TEST_DB = os.environ.get("SMB_TEST_DB", "shangmao_test")


def _url(user: str, password: str, db: str) -> str:
    return f"postgresql+psycopg://{user}:{password}@{_PG_HOST}:{_PG_PORT}/{db}"


ADMIN_URL = _url("postgres", _SUPER_PASSWORD, TEST_DB)
APP_URL = _url("smb_app", _APP_PASSWORD, TEST_DB)

# 让被测代码里的 Settings() 默认指向测试库；应用身份用 smb_app。
os.environ["SMB_DATABASE_URL"] = APP_URL
os.environ["SMB_MIGRATION_DATABASE_URL"] = ADMIN_URL


def _ensure_database() -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", TEST_DB):
        raise RuntimeError(f"SMB_TEST_DB 只能是小写字母、数字和下划线: {TEST_DB!r}")
    maintenance = create_engine(
        _url("postgres", _SUPER_PASSWORD, "shangmao"), isolation_level="AUTOCOMMIT"
    )
    with maintenance.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": TEST_DB}
        ).scalar()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{TEST_DB}"'))
    maintenance.dispose()

    target = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    with target.connect() as conn:
        conn.execute(
            text(
                "DO $$ BEGIN "
                "IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN "
                "CREATE EXTENSION IF NOT EXISTS vector; "
                "END IF; END $$;"
            )
        )
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        conn.execute(text(f'GRANT CONNECT, TEMP ON DATABASE "{TEST_DB}" TO smb_app'))
        conn.execute(text("GRANT USAGE ON SCHEMA public TO smb_app, smb_staff, smb_sales"))
    target.dispose()


def _truncate_all(conn: object) -> None:
    rows = conn.execute(  # type: ignore[attr-defined]
        text(
            "SELECT tablename FROM pg_tables "
            "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
        )
    )
    names = [r[0] for r in rows]
    if names:
        quoted = ", ".join(f'"{n}"' for n in names)
        conn.execute(text(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE"))  # type: ignore[attr-defined]


def _run_migrations() -> None:
    cfg = Config(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session")
def admin_engine() -> Iterator[Engine]:
    """表所有者连接。依赖它的测试会先触发建库和迁移。"""
    _ensure_database()
    _run_migrations()
    engine = create_engine(ADMIN_URL, pool_pre_ping=True)
    with engine.begin() as conn:
        _truncate_all(conn)
    yield engine
    with engine.begin() as conn:
        _truncate_all(conn)
    engine.dispose()


@pytest.fixture(scope="session")
def app_engine(admin_engine: Engine) -> Iterator[Engine]:
    """应用连接：smb_app，受行级安全约束。"""
    engine = create_engine(APP_URL, pool_pre_ping=True)
    yield engine
    engine.dispose()


RoleSession = Callable[..., "contextmanager[Session]"]


@pytest.fixture
def as_role(app_engine: Engine) -> RoleSession:
    """按（租户、用户、业务角色）打开一个受行级安全约束的会话。

    用法：with as_role(tenant, "boss-1", "boss") as s: ...
    """

    @contextmanager
    def _open(tenant_id: str, user_id: str, role: str) -> Iterator[Session]:
        with rls_session(tenant_id, user_id, role, engine=app_engine) as session:
            yield session

    return _open


class Seed:
    """造数助手。每个实例对应一个全新租户。"""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.tenant_id = f"t-{uuid.uuid4().hex[:12]}"

    def session(self) -> Session:
        return Session(self.engine)

    def backdate_action(
        self, action_id: int, created_at: str, *, tenant_id: str | None = None
    ) -> None:
        """测试夹具专用：表所有者重建行以模拟历史创建日，全程保持所有触发器启用。"""
        tid = tenant_id or self.tenant_id
        with self.session() as adm:
            row = (
                adm.execute(
                    text(
                        "DELETE FROM act_action_records"
                        " WHERE tenant_id = :t AND action_id = :aid"
                        " RETURNING action_id, tenant_id, signal_id, card_id, selected_option,"
                        "           owner_role, owner_user_id, billing_customer_id, status,"
                        "           verification_level, due_date, decision_title,"
                        "           decision_detail, source_ref, idempotency_key"
                    ),
                    {"t": tid, "aid": action_id},
                )
                .mappings()
                .one()
            )
            params = dict(row)
            params["created_at"] = created_at
            adm.execute(
                text(
                    "INSERT INTO act_action_records"
                    " (action_id, tenant_id, signal_id, card_id, selected_option,"
                    "  owner_role, owner_user_id, billing_customer_id, status,"
                    "  verification_level, verification_evidence, due_date,"
                    "  decision_title, decision_detail, source_ref, idempotency_key, created_at)"
                    " OVERRIDING SYSTEM VALUE"
                    " VALUES (:action_id, :tenant_id, :signal_id, :card_id, :selected_option,"
                    "  :owner_role, :owner_user_id, :billing_customer_id, 'open',"
                    "  :verification_level, '{}'::jsonb, :due_date,"
                    "  :decision_title, :decision_detail, :source_ref, :idempotency_key,"
                    "  :created_at)"
                ),
                params,
            )
            if row["status"] != "open":
                adm.execute(
                    text(
                        "UPDATE act_action_records SET status = :st"
                        " WHERE tenant_id = :t AND action_id = :aid"
                    ),
                    {"st": row["status"], "t": tid, "aid": action_id},
                )
            adm.commit()


@pytest.fixture
def seed(admin_engine: Engine) -> Seed:
    return Seed(admin_engine)
