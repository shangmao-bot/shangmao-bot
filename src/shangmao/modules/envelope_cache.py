"""请求内源视角缓存（EnvelopeCache）与请求耗时熔断守卫（WO-45）。

设计要点（闭环 P0-1 / P1-2）：
- 所有自定义模块的数据集执行器只能通过本缓存调用既有已审计的 query_* 视角函数，
  严禁直接调用不具备岗位与筛选感知的 concepts.py / primitives.py；
- 同一 HTTP 请求内，多个 widget 共享同一源视角时仅查询 PostgreSQL 一次，
  保证与原生 Tab 0.00 一致并防止重复大查询拖垮数据库。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal

from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import TAB_ROLES, ViewerContext
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    query_efficiency,
    query_operations,
    query_overview,
    query_products,
)
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_fulfillment,
    query_procurement,
)
from shangmao.api.cockpit_schemas import TabEnvelope

SourceTab = Literal[
    "overview",
    "operations",
    "products",
    "efficiency",
    "finance",
    "procurement",
    "fulfillment",
    "expenses-roi",
]

_SOURCE_QUERY_FNS: dict[
    SourceTab, Callable[[Session, ViewerContext, CockpitFilters], TabEnvelope]
] = {
    "overview": query_overview,
    "operations": query_operations,
    "products": query_products,
    "efficiency": query_efficiency,
    "finance": query_finance,
    "procurement": query_procurement,
    "fulfillment": query_fulfillment,
    "expenses-roi": query_expenses_roi,
}

DEFAULT_REQUEST_BUDGET_SECONDS = 15.0


class EnvelopeCache:
    """单次 HTTP 请求生命周期内的源 Tab 记忆缓存。"""

    def __init__(
        self,
        session: Session,
        viewer: ViewerContext,
        filters: CockpitFilters,
        *,
        budget_seconds: float = DEFAULT_REQUEST_BUDGET_SECONDS,
    ) -> None:
        self._session = session
        self._viewer = viewer
        self._filters = filters
        self._budget_seconds = budget_seconds
        self._started_at = time.monotonic()
        self._cache: dict[SourceTab, TabEnvelope] = {}
        self.db_calls: int = 0

    @property
    def session(self) -> Session:
        return self._session

    @property
    def viewer(self) -> ViewerContext:
        return self._viewer

    @property
    def filters(self) -> CockpitFilters:
        return self._filters

    def check_budget(self) -> None:
        elapsed = time.monotonic() - self._started_at
        if elapsed > self._budget_seconds:
            raise TimeoutError(
                f"自定义模块本次请求已超过总耗时上限（{self._budget_seconds:.0f}秒），已中止后续查询"
            )

    def get(self, source_tab: SourceTab) -> TabEnvelope:
        """在调用者 rls_session 内获取并缓存指定源视角的 TabEnvelope。"""
        if source_tab in self._cache:
            return self._cache[source_tab]
        self.check_budget()
        allowed_roles = TAB_ROLES.get(source_tab, frozenset())
        if self._viewer.role not in allowed_roles:
            raise PermissionError(f"当前岗位（{self._viewer.role}）无权读取源视角 {source_tab}")
        fn = _SOURCE_QUERY_FNS[source_tab]
        env = fn(self._session, self._viewer, self._filters)
        self._cache[source_tab] = env
        self.db_calls += 1
        return env
