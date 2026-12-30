"""FastAPI 驾驶舱工作台路由（/cockpit 与 /api/workbench/*）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import queue
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from threading import Condition
from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from starlette.types import Receive, Scope, Send

from shangmao.api import advisor_harness as _advisor_harness
from shangmao.api import advisor_router as _advisor_router
from shangmao.api import cloud_advisor as _cloud_advisor
from shangmao.api import expert_membership_mcp as _expert_membership
from shangmao.api.advisor_knowledge import (
    hydrate_advisor_knowledge,
    load_tenant_revoked_cards,
    restore_knowledge_card,
    revoke_knowledge_card,
)
from shangmao.api.advisor_request_context import _AdvisorRequestContext, _RequestDeadline
from shangmao.api.ai_advisor import (
    _GENERIC_STORE_STEM_RE,
    _GENERIC_STORE_TERMS,
    _ROLE_LABELS,
    ADVISOR_DATE_RE,
    ADVISOR_STATEMENT_TIMEOUT_MS,
    ADVISOR_TOTAL_DEADLINE_SECONDS,
    AdvisorPolishContext,
    AdvisorRateLimitError,
    _extract_asked_rep_name,
    advisor_request_slot,
    build_advisor_draft,
    build_fictional_no_ledger_response,
    match_advisor_products,
    match_advisor_stores,
    maybe_polish_advisor_reply,
)
from shangmao.api.alert_radar import execute_alert_action, query_alert_radar, query_gift_margin
from shangmao.api.auth_routes import is_mobile_user_agent
from shangmao.api.cockpit_assets import (
    COCKPIT_ASSETS_STALE_HEADER,
    COCKPIT_BUILD_EXPECTED_HEADER,
    COCKPIT_BUILD_HEADER,
    COCKPIT_HTML_CACHE_HEADERS,
    build_stale_assets_http_exception,
    get_cockpit_build_hash,
    inject_cockpit_asset_versions,
    is_cockpit_build_current,
)
from shangmao.api.cockpit_auth import (
    ALL_ROLES,
    SCM_COST_ROLES,
    STAFF_ROLE_SET,
    TAB_ROLES,
    ViewerContext,
    build_login_redirect,
    contains_sensitive_keys,
    needs_login_redirect,
    require_not_demo,
    require_roles,
    require_same_origin,
    require_write_allowed,
    resolve_viewer,
    try_resolve_viewer,
)
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    issue_detail_link,
    query_bootstrap,
    query_data_ontology,
    query_efficiency,
    query_operations,
    query_overview,
    query_products,
    query_weekly,
    resolve_filters,
)
from shangmao.api.cockpit_queries_interactive import (
    execute_confirm_rule,
    execute_replay_quarantine,
    execute_revoke_rule,
    query_attribution,
    query_discover,
    query_preview_rule,
    query_quarantine,
)
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_fulfillment,
    query_procurement,
)
from shangmao.api.cockpit_schemas import (
    AdvisorChatRequest,
    AdvisorChatResponse,
    AlertActionRequest,
    BootstrapResponse,
    CloudAdvisorActivateRequest,
    CloudAdvisorByokRequest,
    CloudAdvisorByokTestRequest,
    CloudAdvisorRedeemRequest,
    CloudAdvisorSettingsRequest,
    ConfirmRuleRequest,
    DetailLinkResponse,
    ExpertMembershipActivateRequest,
    ExpertMembershipToggleRequest,
    KnowledgeCardRevokeRequest,
    PreviewRuleRequest,
    ReplayQuarantineRequest,
    RevokeRuleRequest,
    TabDescriptor,
    TabEnvelope,
)
from shangmao.api.distill_routes import (
    DISTILL_TAB_ID,
    DISTILL_TAB_TITLE,
    probe_distill_tab_status,
    register_distill_routes,
)
from shangmao.api.legal import inject_agpl_footer
from shangmao.api.order_routes import register_order_routes
from shangmao.api.output_verifier import finalize_advisor_response_for_delivery
from shangmao.api.target_profit_routes import register_target_profit_routes
from shangmao.db.engine import app_engine
from shangmao.db.session import http_readonly_rls_session, rls_session
from shangmao.diagnosis import record_diagnosis_snapshot_db
from shangmao.modules.routes import register_module_routes
from shangmao.roles.ontology import resolve_effective_role_lens
from shangmao.security.signed_link import LinkSecretNotConfiguredError

logger = logging.getLogger(__name__)
LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_STATIC_COCKPIT = Path(__file__).parent / "static" / "cockpit"


def _common_filters(
    period_start: date | None = None,
    period_end: date | None = None,
    preset: Literal["7d", "30d"] | None = None,
    as_of_date: date | None = None,
    dim_key: str | None = None,
    dim_node: str | None = None,
    dimension_as_of: Literal["event_date", "current"] = "event_date",
    warehouse: str | None = None,
    sku: str | None = None,
    category: str | None = None,
) -> dict[str, str | None]:
    return {
        "period_start": period_start.isoformat() if period_start else None,
        "period_end": period_end.isoformat() if period_end else None,
        "preset": preset,
        "as_of_date": as_of_date.isoformat() if as_of_date else None,
        "dim_key": dim_key,
        "dim_node": dim_node,
        "dimension_as_of": dimension_as_of,
        "warehouse": warehouse,
        "sku": sku,
        "category": category,
    }


FilterDep = Annotated[dict[str, str | None], Depends(_common_filters)]


def _lock_cloud_daily_cap(session: Session, **kwargs: Any) -> bool:
    return _cloud_advisor.lock_and_verify_daily_credit_headroom(session, **kwargs)


_EXPLICIT_DATE_RANGE_RE = re.compile(
    r"(?:(?P<sy>\d{4})年)?(?P<sm>\d{1,2})月(?P<sd>\d{1,2})[日号]?"
    r"\s*(?:至|到|~|～|—|–|-)\s*"
    r"(?:(?P<ey>\d{4})年)?(?:(?P<em>\d{1,2})月)?(?P<ed>\d{1,2})[日号]"
    r"|(?<![A-Za-z0-9])(?P<isy>\d{4})[-/](?P<ism>\d{1,2})[-/](?P<isd>\d{1,2})"
    r"\s*(?:至|到|~|～|—|–|-)\s*"
    r"(?:(?P<iey>\d{4})[-/])?(?P<iem>\d{1,2})[-/](?P<ied>\d{1,2})(?![0-9])"
    r"|(?<![A-Za-z0-9])(?P<ssm>\d{1,2})/(?P<ssd>\d{1,2})"
    r"\s*(?:至|到|~|～|-)\s*"
    r"(?P<sem>\d{1,2})/(?P<sed>\d{1,2})(?![0-9])"
)
_KEEP_PREV_STORE_RE = re.compile(r"这家|那家|该店|原门店|同一家|同一门店|同门店|这店|那店|本门店")
_KEEP_PREV_PRODUCT_RE = re.compile(r"同款|这款|这个商品|这款商品|该商品|原商品|同一商品|这品|该品")
_COMPARE_CUE_RE = re.compile(
    r"(?:对比|比较|相比|相较|比一下|比一比|PK|pk|vs|VS|"
    r"哪个(?:卖得|更|表现)?(?:好|多|高|强|差|低)|"
    r"哪款(?:卖得|更|表现)?(?:好|多|高|强|差|低)|"
    r"哪家(?:卖得|更|表现)?(?:好|多|高|强|差|低)|"
    r"谁(?:卖得|更)?(?:多|好|高)|差多少|差距)"
)
# 无同口径信号时的外发提示；Harness 接管本轮时会剥离该句（它确实会发起外部查账请求）
_NO_SIGNAL_NO_EGRESS_NOTICE = " · 没有可供外部分析的同口径指标，保留本机结果，未发起外部请求。"
_SSE_HEARTBEAT_SECONDS = 10.0
_SSE_QUEUE_SIZE = 32
_SSE_MAX_INTERMEDIATE_EVENTS = 32
_ADVISOR_TURN_TTL_SECONDS = 120.0
_ADVISOR_TURN_WAIT_SECONDS = 50.0
_ADVISOR_TURN_RECORD_LIMIT = 512
_ADVISOR_TURN_WAITER_LIMIT = 4
_ADVISOR_TURN_WAITER_SLOTS = threading.BoundedSemaphore(_ADVISOR_TURN_WAITER_LIMIT)


def _compute_positive_statement_timeout_ms(
    request_context: _AdvisorRequestContext,
    cap_ms: int,
) -> int:
    """将请求剩余预算转为严格正值的 PostgreSQL statement_timeout（毫秒）。

    PostgreSQL 中 `statement_timeout = 0` 表示永不超时；一旦剩余预算不足 1ms，
    必须在发起任何 SQL 之前立即抛出 `_RequestDeadline`。
    """
    rem_ms = int(request_context.remaining() * 1000)
    if rem_ms <= 0:
        raise _RequestDeadline
    return min(cap_ms, rem_ms)


class _SseEventBuffer:
    def __init__(
        self, maxsize: int = _SSE_QUEUE_SIZE, intermediate_limit: int = _SSE_MAX_INTERMEDIATE_EVENTS
    ) -> None:
        if maxsize < 2:
            raise ValueError("SSE buffer must hold a terminal event and its sentinel")
        self._maxsize = maxsize
        self._intermediate_limit = intermediate_limit
        self._events: deque[dict[str, Any] | None] = deque()
        self._condition = Condition()
        self._intermediate_count = 0
        self._finished = False

    def put(self, event: dict[str, Any]) -> None:
        if event.get("type") in {"final", "error"}:
            raise ValueError("terminal events must use finish()")
        with self._condition:
            if self._finished or self._intermediate_count >= self._intermediate_limit:
                return
            self._intermediate_count += 1
            if len(self._events) >= self._maxsize:
                return
            self._events.append(event)
            self._condition.notify()

    def finish(self, terminal: dict[str, Any]) -> None:
        with self._condition:
            if self._finished:
                return
            self._finished = True
            drop_count = max(0, len(self._events) + 2 - self._maxsize)
            for _ in range(drop_count):
                intermediate_idx = next(
                    (
                        idx
                        for idx, event in enumerate(self._events)
                        if event is not None and event.get("type") not in {"final", "error"}
                    ),
                    None,
                )
                if intermediate_idx is None:
                    raise RuntimeError("SSE buffer cannot evict enough intermediate events")
                del self._events[intermediate_idx]
            self._events.append(terminal)
            self._events.append(None)
            self._condition.notify_all()

    def abort(self) -> None:
        with self._condition:
            if self._finished:
                return
            self._finished = True
            self._events.clear()
            self._events.append(None)
            self._condition.notify_all()

    def get(self, timeout: float) -> dict[str, Any] | None:
        with self._condition:
            if not self._condition.wait_for(lambda: bool(self._events), timeout=timeout):
                raise queue.Empty
            return self._events.popleft()


class _AdvisorStreamingResponse(StreamingResponse):
    def __init__(self, content: Any, *, on_disconnect: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(content, **kwargs)
        self._on_disconnect = on_disconnect

    def _notify_disconnect(self) -> None:
        with contextlib.suppress(Exception):
            self._on_disconnect()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with anyio.create_task_group() as task_group:

            async def run_stream() -> None:
                try:
                    await self.stream_response(send)
                except OSError:
                    self._notify_disconnect()
                finally:
                    task_group.cancel_scope.cancel()

            async def run_disconnect_listener() -> None:
                await self.listen_for_disconnect(receive)
                self._notify_disconnect()
                task_group.cancel_scope.cancel()

            task_group.start_soon(run_stream)
            task_group.start_soon(run_disconnect_listener)


@dataclass
class _AdvisorTurnRecord:
    fingerprint: str
    created_at: float
    role_context: tuple[str, str, bool, str] = ("", "", False, "")
    build_current: bool = True
    done: threading.Event = field(default_factory=threading.Event)
    response: AdvisorChatResponse | None = None
    error_status: int | None = None
    error_message: str = ""
    error_headers: dict[str, str] = field(default_factory=dict)


_ADVISOR_TURN_LOCK = threading.Lock()
_ADVISOR_TURN_RECORDS: dict[tuple[str, str, str], _AdvisorTurnRecord] = {}
_TRANSIENT_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})


def _claim_advisor_turn(
    viewer: ViewerContext, request: Request, body: AdvisorChatRequest
) -> tuple[_AdvisorTurnRecord | None, bool]:
    request_id = body.request_id
    if not request_id:
        return None, True
    canonical_body = body.model_dump(mode="json", exclude={"request_id"})
    fingerprint = hashlib.sha256(
        (
            json.dumps(canonical_body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "?"
            + request.url.query
        ).encode("utf-8")
    ).hexdigest()
    role_ctx = (
        str(viewer.role),
        str(body.role_lens or ""),
        bool(viewer.is_demo),
        str(viewer.auth_method),
    )
    req_headers = getattr(request, "headers", None)
    build_ok = (
        True
        if req_headers is None
        else bool(is_cockpit_build_current(req_headers.get(COCKPIT_BUILD_HEADER)))
    )
    key = (viewer.tenant_id, viewer.user_id, request_id)
    now = time.monotonic()
    with _ADVISOR_TURN_LOCK:
        stale = [
            old_key
            for old_key, record in _ADVISOR_TURN_RECORDS.items()
            if record.done.is_set() and now - record.created_at > _ADVISOR_TURN_TTL_SECONDS
        ]
        for old_key in stale:
            _ADVISOR_TURN_RECORDS.pop(old_key, None)
        existing = _ADVISOR_TURN_RECORDS.get(key)
        if existing is not None:
            if existing.fingerprint != fingerprint:
                raise HTTPException(409, "同一 request ID 不得用于不同提问或筛选条件")
            if existing.role_context != ("", "", False, "") and existing.role_context != role_ctx:
                raise HTTPException(
                    409, "当前会话岗位或权限已变更，请使用新的 request ID 重新发起提问"
                )
            # 若前次为 429/502/503/504 临时失败或静态资源旧哈希降级且已刷新构建头，放行重新执行
            if existing.done.is_set() and (
                existing.error_status in _TRANSIENT_RETRYABLE_STATUSES
                or (not existing.build_current and build_ok)
            ):
                _ADVISOR_TURN_RECORDS.pop(key, None)
            else:
                return existing, False
        if len(_ADVISOR_TURN_RECORDS) >= _ADVISOR_TURN_RECORD_LIMIT:
            completed = [key for key, item in _ADVISOR_TURN_RECORDS.items() if item.done.is_set()]
            if not completed:
                raise HTTPException(429, "进行中的参谋提问过多，请稍后重试")
            oldest = min(completed, key=lambda k: _ADVISOR_TURN_RECORDS[k].created_at)
            _ADVISOR_TURN_RECORDS.pop(oldest, None)
        record = _AdvisorTurnRecord(
            fingerprint=fingerprint,
            created_at=now,
            role_context=role_ctx,
            build_current=build_ok,
        )
        _ADVISOR_TURN_RECORDS[key] = record
        return record, True


def _complete_advisor_turn(record: _AdvisorTurnRecord, result: AdvisorChatResponse) -> None:
    record.response = result
    record.done.set()


def _fail_advisor_turn(
    record: _AdvisorTurnRecord,
    status: int,
    message: str,
    headers: Mapping[str, str] | None = None,
) -> None:
    record.error_status = status
    record.error_message = message
    record.error_headers = dict(headers or {})
    record.done.set()


def _await_advisor_turn(record: _AdvisorTurnRecord) -> AdvisorChatResponse:
    if not record.done.wait(_ADVISOR_TURN_WAIT_SECONDS):
        raise HTTPException(409, "相同提问仍在执行，请稍后使用同一 request ID 取回结果")
    if record.error_status is not None:
        raise HTTPException(record.error_status, record.error_message, headers=record.error_headers)
    if record.response is None:
        raise HTTPException(500, "参谋查询失败，请稍后重试")
    return record.response


def _acquire_advisor_turn_waiter() -> None:
    if not _ADVISOR_TURN_WAITER_SLOTS.acquire(blocking=False):
        raise HTTPException(
            429,
            "等待同一提问结果的请求过多，请稍后重试",
            headers={"Retry-After": "1"},
        )


@contextlib.contextmanager
def _advisor_turn_wait_scope() -> Iterator[None]:
    _acquire_advisor_turn_waiter()
    try:
        yield
    finally:
        _ADVISOR_TURN_WAITER_SLOTS.release()


def _advisor_turn_terminal_event(record: _AdvisorTurnRecord) -> dict[str, Any]:
    try:
        result = _await_advisor_turn(record)
    except HTTPException as exc:
        return {
            "type": "error",
            "status": exc.status_code,
            "message": _http_detail_text(exc.detail),
        }
    return {"type": "final", "response": result.model_dump(mode="json")}


def _http_detail_text(detail: Any) -> str:
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("code") or "请求失败")
    return str(detail or "请求失败")


_HARNESS_CONSENT_REQUIRED_MESSAGE = "启用智能工具查账前必须先勾选明文查账结果外发知情同意"


def _harness_effectively_enabled(
    cfg: _cloud_advisor.CloudAdvisorConfigRow, harness_cfg: _advisor_harness.HarnessSettings
) -> bool:
    return bool(cfg.byok_enabled and harness_cfg.enabled and harness_cfg.plaintext_consent)


def _sync_harness_after_byok(
    viewer: ViewerContext,
    byok_res: Mapping[str, Any],
    body: CloudAdvisorByokRequest,
    config_dir: Path | None,
) -> dict[str, Any]:
    """BYOK 保存后同步 Harness 开关并回传生效态。

    - BYOK 开启：按勾选写入；停用 BYOK：Harness 依赖 BYOK，随之关闭（知情同意记录保留）。
    """
    if byok_res.get("byok_enabled"):
        settings = _advisor_harness.save_harness_settings(
            viewer.tenant_id,
            bool(body.harness_enabled),
            bool(body.harness_plaintext_consent),
            viewer.user_id,
            config_dir,
        )
        return {
            "byok_harness_enabled": settings.enabled and settings.plaintext_consent,
            "byok_harness_consent_at": settings.consent_accepted_at,
        }
    current = _advisor_harness.load_harness_settings(viewer.tenant_id, config_dir)
    if not current.enabled:
        return {
            "byok_harness_enabled": False,
            "byok_harness_consent_at": current.consent_accepted_at,
        }
    closed = _advisor_harness.save_harness_settings(
        viewer.tenant_id,
        False,
        current.plaintext_consent,
        viewer.user_id,
        config_dir,
    )
    return {
        "byok_harness_enabled": False,
        "byok_harness_consent_at": closed.consent_accepted_at,
    }


def _advisor_question_scope(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    body: AdvisorChatRequest,
    turn: _advisor_router.TurnPreprocessResult,
) -> tuple[CockpitFilters, str | None, str]:
    """问题中明确指定的对象优先。追问只恢复筛选条件，取数仍走本轮权限。"""
    # 去掉中文日期间的空格，保留 “SKU 2026” 等英文与编号间的分隔。
    msg = re.sub(r"(?<![A-Za-z0-9]) | (?![A-Za-z0-9])", "", " ".join(body.message.split()))
    req_turn_age_sec = _advisor_router.compute_turn_age_seconds(body.prev_turn_ts)
    if body.origin_source == "card" and (
        body.prev_scope is None
        or body.prev_turn_ts is None
        or req_turn_age_sec is None
        or not (0.0 <= float(req_turn_age_sec) <= 600.0)
    ):
        return (
            filters,
            None,
            (
                "来源卡片已超过 10 分钟有效期，已停止按旧卡范围查询以免误查全公司数据；"
                "请重新发起提问生成新卡片。"
            ),
        )
    is_explicit_card_origin = bool(
        body.prev_scope is not None
        and body.prev_turn_ts is not None
        and (body.origin_source == "card" or bool(body.intent))
    )
    if (
        is_explicit_card_origin
        and req_turn_age_sec is not None
        and not (0.0 <= float(req_turn_age_sec) <= 600.0)
    ):
        return (
            filters,
            None,
            (
                "来源卡片已超过 10 分钟有效期，已停止按旧卡范围查询以免误查全公司数据；"
                "请重新发起提问生成新卡片。"
            ),
        )
    is_fresh_card_origin = bool(
        is_explicit_card_origin
        and req_turn_age_sec is not None
        and 0.0 <= float(req_turn_age_sec) <= 600.0
    )
    previous = body.prev_scope if (turn.inherited_context or is_fresh_card_origin) else None
    cutoff = date.fromisoformat(filters.as_of_date)
    # 先保存本轮有效查询上界（cutoff）与账本时钟（clock_anchor），
    # 严禁被上轮历史统计期末日（previous.as_of_date）覆盖成新的“今天/本月”。
    clock_anchor = cutoff
    latest = filters.latest_sales_date
    if latest is not None and date.fromisoformat(filters.period_start) <= latest < clock_anchor:
        clock_anchor = latest
    if re.search("文章|原文|出处|引用来源|原始报道", msg) and re.search(
        "知识库|新经销|内参|查找|检索|搜索|引用|报道", msg
    ):
        return (
            filters,
            None,
            (
                "本轮没有检索新经销公司知识库原文，无法提供文章或出处。"
                "请在公司知识库中检索原文。如要查本机账本，可直接问库存或销售情况。"
            ),
        )
    if (
        re.search("退货|销退", msg)
        and re.search("门店|哪家|客户", msg)
        and re.search("最大|最高|最多|排行|排名|排第|前几", msg)
    ):
        return filters, None, "暂不支持按门店对退货金额排序，请按门店核对退货明细。"
    if previous:
        if (
            not previous.period_start <= previous.as_of_date < previous.period_end
            or previous.as_of_date > cutoff
        ):
            return filters, None, "上轮区间无效，请重新选择日期。"
        filters = replace(
            filters,
            period_start=previous.period_start.isoformat(),
            period_end=previous.period_end.isoformat(),
            as_of_date=previous.as_of_date.isoformat(),
            category=previous.category,
            sku=previous.sku,
            store_key=previous.store_key,
        )
    if (
        turn.inherited_context
        and turn.effective_intent == "growth_meta_diagnosis"
        and (not previous or not previous.store_key)
    ):
        return filters, None, "请补充要继续核查的门店名称或编号，我会按当前权限重新查账。"

    # 日期换成半开区间：相对日期锚定 clock_anchor，显式年月与起止区间以 cutoff 为上界。
    anchor = clock_anchor
    _rel_cmp_period = r"(?:上(?:一)?个?(?:月|账期|周期)|上月|上一期|上期|上周|上星期|昨天|昨日)"
    _rel_cmp_mod = (
        r"(?:(?:的)?(?:同(?:一)?(?:时期|期)|平均值|均值|平均|整体|综合|"
        r"水平|表现|业绩|数据|销售|销量|营收|情况|数字|结果|口径|基数|标准))*"
    )
    _rel_cmp_as_bench = (
        r"(?:为|是|系|属于|作|作为|做|做成|当|当作|当做|当成|看作|看成|视作|视为|用作|拿来作?|拿来当(?:作|做)?|算作)\s*"
        r"(?:基准|参照(?:物|系|口径|标准)?|参考(?:值|系|口径|标准)?|对比(?:基准|口径)?|比较(?:基准|口径)?|"
        r"相比|比起来?|对照(?:口径|标准)?|基期|基数|标准|口径|标尺|标杆|尺度)"
    )
    _rel_cmp_strip_re = re.compile(
        rf"(?:比起|相比(?:于|起|之下|下来)?|相较(?:于|起|之下)?|较之(?:于)?|对比(?:起|之下|下来)?|对照(?:起|下来)?|相对(?:于)?|参照|参考|"
        rf"不如|不及|赶不上|比不上|不比|差于|逊于|少于|低于|高于|多于|超过|优于|(?:还)?(?:没有|没)|比|和|跟|与|较)\s*"
        rf"{_rel_cmp_period}{_rel_cmp_mod}"
        rf"(?:\s*(?:{_rel_cmp_as_bench}|"
        rf"(?:基准|参照|参考|对比|比较|相比|比起来?|对照|基期|口径|标尺|标杆)|"
        rf"(?:来|去)?(?:对比|比较|相比|对照|衡量|看|说|算|比)(?:着看|一下|下来|起来|分析)?|着看|多|少|高|低|好|差|强|弱|而言))?"
        rf"|(?:按照|依照|根据|以|拿|用|按|照|依|据|把|将|视|和|跟|与|同|比|较)\s*{_rel_cmp_period}{_rel_cmp_mod}\s*"
        rf"(?:{_rel_cmp_as_bench}|"
        rf"(?:的)?(?:口径|基准|参照|参考|基数|基期|标准|标尺|标杆)(?:\s*(?:来|去)?(?:衡量|对比|比较|相比|对照|看|说|算|比)(?:着看|一下|下来|起来|分析)?)?|"
        rf"(?:来|去)?(?:相比|比较|对比|比起来?|对照|衡量|看|说|算|比)(?:着看|一下|下来|之下|起来|分析)?|着看|而言)"
        rf"|{_rel_cmp_period}{_rel_cmp_mod}\s*"
        rf"(?:{_rel_cmp_as_bench}|"
        rf"(?:的)?(?:对比|比较|相比|对照)(?:着看|一下|下来|之下|起来|分析)?|比起来)"
    )
    msg_for_dates = _rel_cmp_strip_re.sub(" ", msg)
    unsupported = "请在顶部选择要查询的日期区间，再按选定范围查账。"
    _unsup_cal_re = re.compile(
        r"去年|前年|全年|季度|上半年|下半年|上旬|中旬|下旬|[上本这]周[一二三四五六日天]"
        r"|(?<![0-9])\d{4}年度?(?!\s*\d{1,2}月)"
        r"|(?<![0-9])(?:[一二三四五六七八九十]+月|近[一二三四五六七八九十]+天)"
        r"|上(?:个)?月[0-9]|\d+[日号月]?[至到~-]\d+[日号月]|\d+月\d+(?![0-9日号])"
    )
    range_matches = list(_EXPLICIT_DATE_RANGE_RE.finditer(msg_for_dates))
    if len(range_matches) == 1:
        rm = range_matches[0]
        msg_without_range = msg_for_dates[: rm.start()] + " " + msg_for_dates[rm.end() :]
        if list(ADVISOR_DATE_RE.finditer(msg_without_range)) or _unsup_cal_re.search(
            msg_without_range
        ):
            return filters, None, unsupported
        try:
            if rm.group("sm"):
                sy = int(rm.group("sy") or anchor.year)
                sm = int(rm.group("sm"))
                sd = int(rm.group("sd"))
                ey = int(rm.group("ey") or sy)
                em = int(rm.group("em") or sm)
                ed = int(rm.group("ed"))
            elif rm.group("ism"):
                sy = int(rm.group("isy"))
                sm = int(rm.group("ism"))
                sd = int(rm.group("isd"))
                ey = int(rm.group("iey") or sy)
                em = int(rm.group("iem"))
                ed = int(rm.group("ied"))
            else:
                sy = anchor.year
                sm = int(rm.group("ssm"))
                sd = int(rm.group("ssd"))
                ey = sy
                em = int(rm.group("sem"))
                ed = int(rm.group("sed"))
            start = date(sy, sm, sd)
            end_incl = date(ey, em, ed)
        except (TypeError, ValueError, OverflowError):
            return filters, None, unsupported
        if start > end_incl:
            return filters, None, "起止日期顺序有误，请确认开始日期不晚于结束日期。"
        if start > cutoff:
            return filters, None, f"查询日期晚于当前账本截数日 {cutoff}，请先核实数据覆盖范围。"
        eff_end_incl = min(end_incl, cutoff)
        filters = replace(
            filters,
            period_start=start.isoformat(),
            period_end=(eff_end_incl + timedelta(days=1)).isoformat(),
            as_of_date=eff_end_incl.isoformat(),
            default_period_fallback_note=None,
        )
    else:
        time_tokens = list(ADVISOR_DATE_RE.finditer(msg_for_dates))
        if len(range_matches) > 1 or len(time_tokens) > 1 or _unsup_cal_re.search(msg):
            return filters, None, unsupported
        if time_tokens:
            token = time_tokens[0]
            key = token.group()
            is_prev_month_shift = bool(_advisor_router._PREV_MONTH_SHIFT_RE.fullmatch(key))
            is_explicit_cal = bool(token[2] or token[5] or is_prev_month_shift)
            start = anchor
            try:
                if token[2] or token[5]:
                    start = date(
                        int(token[1] or token[4] or anchor.year),
                        int(token[2] or token[5]),
                        int(token[3] or token[6] or 1),
                    )
                    end = start + timedelta(days=1)
                    if not (token[3] or token[6]):
                        end = (start + timedelta(days=32)).replace(day=1)
                elif is_prev_month_shift:
                    base_m_start = (
                        previous.period_start
                        if previous is not None
                        else date.fromisoformat(filters.period_start)
                    ).replace(day=1)
                    end = base_m_start
                    start = (end - timedelta(days=1)).replace(day=1)
                elif key in {"上月", "上个月"}:
                    end = anchor.replace(day=1)
                    start = (end - timedelta(days=1)).replace(day=1)
                elif key in {"本月", "当月", "这个月", "这月"}:
                    start = anchor.replace(day=1)
                    end = anchor + timedelta(days=1)
                elif key in {"本周", "这周"}:
                    start = anchor - timedelta(days=anchor.weekday())
                    end = anchor + timedelta(days=1)
                elif key in {"上周", "上星期"}:
                    end = anchor - timedelta(days=anchor.weekday())
                    start = end - timedelta(days=7)
                elif token[7]:
                    end = anchor + timedelta(days=1)
                    start = end - timedelta(days=int(token[7]))
                else:
                    start = anchor - timedelta(days={"昨天": 1, "昨日": 1, "前天": 2}.get(key, 0))
                    end = start + timedelta(days=1)
            except (ValueError, OverflowError):
                return filters, None, unsupported
            ceiling = cutoff if is_explicit_cal else anchor
            if start > ceiling:
                return (
                    filters,
                    None,
                    f"查询日期晚于当前账本截数日 {ceiling}，请先核实数据覆盖范围。",
                )
            end = min(end, ceiling + timedelta(days=1))
            if start >= end:
                return filters, None, unsupported
            filters = replace(
                filters,
                period_start=start.isoformat(),
                period_end=end.isoformat(),
                as_of_date=(end - timedelta(days=1)).isoformat(),
                default_period_fallback_note=None,
            )

    is_global_reset = bool(_advisor_router.GLOBAL_COMPANY_RESET_RE.search(msg))
    is_store_reset = bool(_advisor_router.STORE_SCOPE_RESET_RE.search(msg))
    is_product_reset = bool(_advisor_router.PRODUCT_SCOPE_RESET_RE.search(msg))
    is_explicit_prod_switch = bool(
        re.search(
            r"(?:换个|换一款|换一个|另查|改查|换成|改成|改为|换为|换查|改看|换看)"
            r"(?:品|商品|单品|货品|产品|品项)?",
            msg,
        )
    )
    if is_global_reset:
        filters = replace(
            filters,
            category=None,
            sku=None,
            store_key=None,
            dim_key=None,
            dim_node=None,
            warehouse=None,
        )
    else:
        if is_store_reset:
            filters = replace(filters, store_key=None)
        if is_product_reset or is_explicit_prod_switch:
            filters = replace(filters, category=None, sku=None)

    if turn.effective_intent not in {"help", "growth_meta_diagnosis"}:
        _variant_tail_lookahead = (
            r"(?![^，,。；;！？!?\n]{0,28}"
            r"(?:礼盒|家庭(?:分享)?装|分享装|餐饮装|量贩装|便携(?:小包)?装|迷你装|试用装|旅行装|组合套装|套装|整箱装|"
            r"新包装|大包装|小包装|软包装|硬包装|散装|混装|精装|简装|罐装|盒装|袋装|瓶装|桶装|听装|杯装|支装|条装|独立包装|"
            r"整箱|大瓶|小瓶|大罐|小罐|大桶|小桶|大袋|小袋|新规格|大规格|小规格|"
            r"定制版|升级版|纪念版|限定版|尊享版|礼享版|青春版|经典版|加强版|浓缩版|低卡版(?:本)?|无糖版(?:本)?|新版本?|"
            r"新口味|原味|甜味|咸味|辣味|酸味|果味|茶味|奶味|柠檬味|蜜桃味|葡萄味|草莓味|桂花味|茉莉味|薄荷味|"
            r"[\u4e00-\u9fff]{1,4}(?<!哪些)(?<!什么)(?<!哪种)(?<!几种)(?<!啥)(?<!多少)口味|"
            r"[\u4e00-\u9fff]{1,3}(?<!哪些)(?<!什么)(?<!哪种)(?<!几种)(?<!啥)(?<!多少)香型|"
            r"无糖|不加糖|零糖|0糖|低糖|微糖|半糖|少糖|有糖|加糖|含糖(?!量|率|度)|代糖|蔗糖|冰糖|木糖醇|赤藓糖醇|"
            r"脱脂|低脂|零脂|0脂|全脂|低卡|零卡|0卡|低盐|无盐|海盐|无添加|气泡|含气|无气|冰镇|"
            r"\d+\s*(?:毫升|升|克|千克|斤|两|ml|ML|l|L|g|kg|KG)))"
        )
        _post_entity_ok_re = re.compile(
            r"^(?:"
            r"[，,。；;！？!?、：:\"”'’」\s]"
            r"|的|在|于|给|到|往|向|从|对|跟|和|与|及|或|以及|呢|吗|呀|啊|吧|么|了"
            r"|这块|这边|那边|那里|这里|里|中|上"
            r"|(?:这款|这个|那款|那个|该|此)(?:产品|商品|单品|品项|货品|货|门店|店|客户)?"
            r"|(?:这家|那家)(?:门店|店|客户)?"
            r"|\d{4}年|\d{1,2}(?:月|日|号)|近\d+天"
            r"|今天|今日|昨天|昨日|前天|本月|上月|这个月|上个月|当月|本周|上周|这周|今年|去年"
            r"|最近|近期|目前|现在|当前|这段|本期|当期|上期|一共|总共|合计|累计|全部|所有|整体|全盘"
            r"|日常|平时|也|都|只|仅|光|再|又|已经|已|曾|别|对比|比较|相比|相较|比|PK|pk|vs|VS"
            r"|(?:含糖量|含糖率|糖度|甜度|酒精度|度数|配料(?:表)?|成分|热量|卡路里|保质期|效期|产地|厂家|品牌|规格|条码|编码|香型|口味)"
            r"(?=\s*(?:是|为|有|多少|几|怎么|咋|如何|高|低|好|多久|多长|呢|吗|[？?]))"
            rf"|{_variant_tail_lookahead}(?:还有|还|有|没有|没|未|不)"
            r"|为啥|为什么|为何|怎么|咋|如何|是不是|好不好|能|可|是"
            r"|做|搞|弄|看|查|算|问|说|讲|聊|谈|拿|用|把|被|让|要|想|该|应|需|值得|适合|建议|经营|相关|有关|方面"
            r"|净销|毛销|销售|卖|销|毛利|利润|退货|销退|退回|退了|进货|采购|进了"
            r"|出货|出库|出了|走了|发了|发货|开了|开单|拿货|进价|成本|单价|客单"
            r"|库存|在库|临期|过期|死货|积压|缺货|断货|动销|铺货|应收|欠款|欠账|货款|回款|收款|费用|返利"
            r"|账期|赊销|业绩|营收|订单|单量|排行|排名|名次|生意|情况|表现|走势|趋势|波动"
            r"|下滑|下降|下跌|增长|上涨|少卖|多卖|掉量|掉单|亏损|倒挂|赚钱|预警|风险|待办"
            r"|资金|安全带|目标|达成|进度|瀑布|健康|体检"
            r"|归因|诊断|分析|核查|盘点|多少|几"
            r")"
        )
        _post_entity_stop_re = re.compile(
            r"(?=[，,。；;！？!?、：:\s]|的|在|和|与|及|呢|吗|呀|啊|吧|"
            r"净销|毛销|销售|卖|销|毛利|退货|销退|库存|临期|应收|欠款|回款|资金|安全带|目标|达成|进度|出货|出库|走了|发了|多少|几|$)"
        )

        def _form_regex(f: str) -> re.Pattern[str]:
            if f.isascii():
                return re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(f)}", re.IGNORECASE)
            return re.compile(re.escape(f))

        def _extract_unmatched_entity_tail(
            text_src: str, hit_forms: list[str], peer_tokens: list[str]
        ) -> tuple[str, str] | None:
            valid_forms = sorted(
                {
                    f
                    for f in hit_forms
                    if f and len(f) >= 2 and _form_regex(f).search(text_src) is not None
                },
                key=len,
                reverse=True,
            )
            if not valid_forms:
                return None
            best_form = valid_forms[0]
            pat = _form_regex(best_form)
            for m_hit in pat.finditer(text_src):
                after = text_src[m_hit.end() :]
                if not after:
                    continue
                if any(pt and len(pt) >= 2 and after.startswith(pt) for pt in peer_tokens):
                    continue
                if _post_entity_ok_re.search(after) is not None:
                    continue
                br_m = re.match(r"^([（(【\[][^）)】\]]{1,18}[）)】\]])", after)
                if br_m:
                    return best_form, br_m.group(1)
                sp = _post_entity_stop_re.split(after, maxsplit=1)[0].strip()
                if (
                    sp
                    and len(sp) <= 16
                    and not re.search(
                        r"(?:怎么|如何|怎样|啥样|什么样|好不好|行不行|大不大|高不高|多不多|"
                        r"做个|做一|算个|算一|看个|看一|查个|查一|经营体检|健康体检)",
                        sp,
                    )
                ):
                    return best_form, sp
            return None

        msg_for_entities = _EXPLICIT_DATE_RANGE_RE.sub(" ", msg)
        has_compare_cue = bool(_COMPARE_CUE_RE.search(msg_for_entities))
        named, categories = match_advisor_products(session, viewer.tenant_id, msg_for_entities)
        matched_stores = match_advisor_stores(session, viewer.tenant_id, msg_for_entities)
        compare_targets: tuple[Literal["sku", "category", "store"], tuple[str, str]] | None = None
        if has_compare_cue and len(named) == 2 and not categories and len(matched_stores) <= 1:
            compare_targets = ("sku", (named[0], named[1]))
        elif has_compare_cue and len(categories) == 2 and not named and len(matched_stores) <= 1:
            cat_pair = sorted(categories)
            compare_targets = ("category", (cat_pair[0], cat_pair[1]))
        elif (
            has_compare_cue
            and len(matched_stores) == 2
            and len(named) <= 1
            and len(categories) <= 1
        ):
            compare_targets = ("store", (matched_stores[0][0], matched_stores[1][0]))

        if compare_targets is None:
            if len(categories) > 1 or len(named) > 1:
                return filters, None, "请指定一个商品或品类，我会分别核算。"
            if len(matched_stores) > 1:
                return filters, None, "请指定一个客户或门店，我会分别核算。"

        msg_entity_probe = ADVISOR_DATE_RE.sub(" ", msg_for_entities)
        matched_p_name = ""
        matched_p_forms: list[str] = []
        for idx_p, sku_p in enumerate(named):
            p_nm_row = session.execute(
                text("SELECT name FROM std_products WHERE tenant_id = :t AND sku = :s LIMIT 1"),
                {"t": viewer.tenant_id, "s": sku_p},
            ).first()
            cur_p_name = str(p_nm_row[0] or "").strip() if p_nm_row else ""
            if idx_p == 0:
                matched_p_name = cur_p_name
            p_no_sp = re.sub(r"\s+", "", cur_p_name)
            p_base = re.split(r"[\s（(【\[]", cur_p_name, maxsplit=1)[0].strip()
            matched_p_forms.extend([x for x in (cur_p_name, p_no_sp, str(sku_p), p_base) if x])

        matched_s_name = matched_stores[0][1] if matched_stores else ""
        matched_s_forms: list[str] = []
        for _s_key, cur_s_name in matched_stores:
            if cur_s_name:
                s_no_dot = cur_s_name.replace("·", "")
                s_tail = cur_s_name.split("·", 1)[1].strip() if "·" in cur_s_name else ""
                matched_s_forms.extend([x for x in (cur_s_name, s_no_dot, s_tail) if x])

        if compare_targets is None and named and matched_p_forms:
            p_tail_hit = _extract_unmatched_entity_tail(
                msg_entity_probe, matched_p_forms, [*matched_s_forms, *categories]
            )
            if p_tail_hit is not None:
                hit_lbl, tail_v = p_tail_hit
                full_var = f"{hit_lbl}{tail_v}"
                return (
                    filters,
                    None,
                    (
                        f"未在当前账本中找到商品「{full_var}」"
                        f"（当前仅建档「{matched_p_name or hit_lbl}」），"
                        "请先确认具体品项或 SKU 编码后重试。"
                    ),
                )

        _store_branch_tail_re = re.compile(
            r"^(?:[（(【\[·_-]|.*"
            r"(?:店|分号|柜|档口|窗口|点|站|部|门市|商行|超市|便利店|商场|卖场|专卖|亭|铺|栈|社|坊|馆|中心|广场|大厦|校区|院|号|区)$)"
        )
        if compare_targets is None and matched_stores and matched_s_forms:
            s_tail_hit = _extract_unmatched_entity_tail(
                msg_entity_probe, matched_s_forms, [*matched_p_forms, *categories]
            )
            if s_tail_hit is not None and _store_branch_tail_re.search(s_tail_hit[1]):
                hit_slbl, stail_v = s_tail_hit
                full_svar = f"{hit_slbl}{stail_v}"
                return (
                    filters,
                    None,
                    (
                        f"未在当前账本中找到门店「{full_svar}」"
                        f"（当前仅建档「{matched_s_name}」），"
                        "请核对门店名称或编号后重试。"
                    ),
                )

        matched_cat: str | None = None
        if compare_targets is not None and compare_targets[0] in {"sku", "category"}:
            clear_prev_store = bool(
                previous is not None
                and previous.store_key
                and not matched_stores
                and not _KEEP_PREV_STORE_RE.search(msg)
            )
            filters = replace(
                filters,
                category=None,
                sku=None,
                store_key=(None if clear_prev_store else filters.store_key),
                compare_targets=compare_targets,
            )
        elif named:
            # Z-P1-10：跨轮切商品且本轮未点名门店或“这家店”指代时，清空残留旧门店
            clear_prev_store = bool(
                previous is not None
                and previous.store_key
                and not matched_stores
                and not _KEEP_PREV_STORE_RE.search(msg)
            )
            filters = replace(
                filters,
                category=None,
                sku=named[0],
                store_key=(None if clear_prev_store else filters.store_key),
            )
        elif categories:
            matched_cat = next(iter(categories))
            clear_prev_store = bool(
                previous is not None
                and previous.store_key
                and not matched_stores
                and not _KEEP_PREV_STORE_RE.search(msg)
            )
            filters = replace(
                filters,
                category=matched_cat,
                sku=None,
                store_key=(None if clear_prev_store else filters.store_key),
            )
        if compare_targets is not None and compare_targets[0] == "store":
            clear_prev_prod = bool(
                previous is not None
                and (previous.sku or previous.category)
                and not named
                and not categories
                and not _KEEP_PREV_PRODUCT_RE.search(msg)
            )
            filters = replace(
                filters,
                store_key=None,
                sku=(None if clear_prev_prod else filters.sku),
                category=(None if clear_prev_prod else filters.category),
                compare_targets=compare_targets,
            )
        elif matched_stores:
            # Z-P1-10：跨轮切门店且本轮未点名商品/品类或“同款/该商品”指代时，清空残留旧商品/品类
            clear_prev_prod = bool(
                previous is not None
                and (previous.sku or previous.category)
                and not named
                and not categories
                and not _KEEP_PREV_PRODUCT_RE.search(msg)
            )
            filters = replace(
                filters,
                store_key=matched_stores[0][0],
                sku=(None if clear_prev_prod else filters.sku),
                category=(None if clear_prev_prod else filters.category),
            )

        # 逐维检查未命中的显式门店与显式商品（严禁命中一维后静默丢弃另一维未知条件）
        msg_for_clean = _EXPLICIT_DATE_RANGE_RE.sub(" ", msg_for_dates)
        clean_msg = _advisor_router.COMPANY_RESET_RE.sub(
            " ", ADVISOR_DATE_RE.sub(" ", msg_for_clean)
        )
        clean_msg = _advisor_router.STORE_SCOPE_RESET_RE.sub(" ", clean_msg)
        clean_msg = _advisor_router.PRODUCT_SCOPE_RESET_RE.sub(" ", clean_msg)
        kept_clauses: list[str] = []
        for raw_cl in re.split(r"[，,；;。！？!\n]+", clean_msg):
            cl_s = raw_cl.strip()
            if not cl_s:
                continue
            cl_dir = _advisor_router.evaluate_utterance_channel_directives(cl_s)
            _tr, cl_ur, cl_up = _advisor_router.parse_explicit_restriction_unlocks(cl_s)
            if (
                cl_dir.forbid_remote or cl_dir.forbid_paid or cl_dir.forbid_polish or cl_ur or cl_up
            ) and not any(
                tok and tok in cl_s for tok in [*matched_p_forms, *matched_s_forms, *categories]
            ):
                continue
            kept_clauses.append(cl_s)
        clean_msg = "，".join(kept_clauses)
        _lead_verb_re = re.compile(
            r"^(?:那换个(?:品|商品|单品|产品|货品|品项)[，,：:\s]*|"
            r"换个(?:品|商品|单品|产品|货品|品项)[，,：:\s]*|"
            r"换一款(?:品|商品|单品|产品)?[，,：:\s]*|"
            r"(?:(?:我(?:们)?|咱们?)(?:想|要|先|再|来)?|(?:想|要))"
            r"(?:看看|看下|看一下|查看|查询|查查|查下|查一下|了解(?:一下)?|问问|问一下|算算|算一下|统计(?:一下)?)[，,：:\s]*|"
            r"那|另外|再看看|还有|顺便|改查|换成|换查|改看|换看|再查|查查|那查|帮我看看|帮我查一下|"
            r"帮我查下|帮我看下|帮我了解一下|请帮我|请问|公司|全公司|咱们公司|我们公司|"
            r"查一下|查下|看看|看下|查询|查看|了解一下|了解|统计一下|统计|算一下|算下|告诉我|帮我|"
            r"结合|综合|根据|依据|基于|参照|参考|围绕|配合|"
            r"还有多少|有多少|一共多少|总共多少|还差多少|还欠多少|"
            r"有哪些|哪些|哪家|哪个|什么|近期|最近|目前|当前|现在|眼下|当下|迄今|账上|账面|新开|"
            r"销量下滑的?|下滑的?|亏损的?|沉默的?|流失的?|活跃的?|高潜的?)+"
        )
        _metric_noun_pat = (
            r"(?:净销售额?|毛销售额?|销售额?|毛销|净销|销量|销售量|销售|营收|业绩|"
            r"毛利一|毛利二|毛利三|毛利额?|毛利率|利润额?|利润率?|"
            r"退货额?|退货率?|退货量?|销退额?|销退率?|退货|销退|"
            r"进货额?|进货量?|采购额?|库存额?|库存量?|库存|临期|过期|死货|"
            r"应收账款|应收余额|应收款?|欠款额?|欠款|回款额?|回款率?|回款|收款|"
            r"费用额?|费用率?|费销比|费用|返利额?|返利|"
            r"客单价|单店产出|订单数|订单量|开单数|开单量|开单率|铺货率|动销率|周转天数)"
        )
        _metric_coord_re = re.compile(
            rf"^(?:{_metric_noun_pat})(?:[\s、，,/和与及跟或]|以及|还有|对比|相比)*(?:{_metric_noun_pat})?(?:[和与及跟或]|以及|还有)?$"
        )
        _bad_stem_chars = set("哪什多怎如吗呢呀啊么吧的里有没为最")
        _generic_st_stems = {
            "哪家",
            "哪些",
            "单个",
            "所有",
            "全部",
            "活跃",
            "沉默",
            "流失",
            "空白",
            "重点",
            "核心",
            "高潜",
            "腰部",
            "尾部",
            "头部",
            "标杆",
            "样板",
            "问题",
            "亏损",
            "异常",
            "夫妻",
            "夫妻老婆",
            "终端",
            "渠道",
            "同城",
            "新开",
            "拜访",
            "同业态",
            "这家",
            "那家",
            "同一家",
            "同一",
            "还是这家",
            "还是那家",
            "仍是",
            "还是",
            "依然是",
            "依旧是",
            "原来",
            "仍是原来",
            "还是原来",
            "这个",
            "那个",
            "社区",
            "小型",
            "大型",
            "连锁",
            "乡镇",
            "城区",
            "县城",
            "周边",
            "普通",
            "一般",
        }
        _st_suffix_pat = (
            r"(?:生鲜超市|生鲜店|零食店|折扣店|烟酒店|杂货店|食杂店|副食店|水果店|母婴店|"
            r"专卖店|专营店|集合店|旗舰店|连锁店|校园店|社区店|体验店|形象店|直营店|加盟店|"
            r"烘焙店|饮品店|奶茶店|餐饮店|药店|饭店|酒店|快闪店|快闪柜|专柜|"
            r"总店|分店|分号|[一二三四五六七八九十\d]+号?店|中心店|广场店|车站店|"
            r"购物中心|供销社|门市部|经营部|批发部|服务部|"
            r"商贸行|贸易行|批发行|食杂铺|杂货铺|售货亭|报刊亭|便利亭|小栈|客栈|茶社|茶楼|餐厅|餐馆|食堂|"
            r"超市|便利店|商行|士多|驿站|小铺|商超|门市|副食|小卖部|百货|烟酒|食杂|商场|卖场|大药房)"
        )
        _st_suffix_re = re.compile(rf"({_st_suffix_pat})$")
        _generic_prod_words = {
            "排行",
            "排名",
            "结构",
            "组合",
            "清单",
            "列表",
            "明细",
            "汇总",
            "总计",
            "毛利",
            "毛利一",
            "毛利率",
            "销售",
            "销售额",
            "净销",
            "净销售额",
            "库存",
            "临期",
            "过期",
            "动销",
            "铺货",
            "滞销",
            "畅销",
            "空白",
            "哪些",
            "哪个",
            "什么",
            "多少",
            "全部",
            "所有",
            "这个",
            "这款",
            "那个",
            "那款",
            "主力",
            "核心",
            "重点",
            "异常",
            "亏损",
            "负毛利",
            "高毛利",
            "低毛利",
            "缺货",
            "积压",
            "分类",
            "品类",
            "大类",
            "情况",
            "数量",
            "金额",
            "货款",
            "业绩",
            "营收",
            "订单",
            "单子",
            "东西",
            "应收",
            "欠款",
            "回款",
            "费用",
            "返利",
            "原因",
            "建议",
            "继续",
            "具体",
            "表现",
            "着看",
            "结合",
            "综合",
            "根据",
            "依据",
            "基于",
        }
        _generic_subjects = {
            "全公司",
            "公司",
            "本月",
            "当月",
            "这月",
            "上月",
            "今年",
            "今天",
            "昨天",
            "前天",
            "本周",
            "上周",
            "这周",
            "这个月",
            "上个月",
            "目前",
            "当前",
            "最近",
            "近期",
            "期间",
            "当期",
            "本期",
            "我",
            "我们",
            "本人",
            "片区",
            "全盘",
            "整体",
            "所有",
            "全部",
            "这个商品",
            "这款商品",
            "这个品",
            "这款品",
            "此品",
            "该品",
            "那个品",
            "那款品",
            "这家店",
            "那家店",
            "同一家店",
            "同一门店",
            "同一客户",
            "还是这家",
            "还是这家店",
            "原门店",
            "该店",
            "该商品",
            "这家门店",
            "那家门店",
            "该门店",
            "此店",
            "此门店",
            "此商品",
            "它",
            "其",
            "门店",
            "客户",
            "商品",
            "产品",
            "渠道",
            "终端",
            "二批",
            "团队",
            "业务员",
            "大家",
            "总计",
            "汇总",
            "各门店",
            "各商品",
            "各品类",
            "全品类",
            "主力品",
            "核心品",
            "重点品",
            "仓库",
            "主仓",
            "这段时间",
            "这阵子",
            "那段时间",
            "最近这段时间",
            "这段",
            "平时",
            "往常",
            "日常",
            "一共",
            "总共",
            "累计",
            "生意",
            "业绩",
            "营收",
            "订单",
            "开单",
        }

        def _is_generic_store_phrase(cand_s: str) -> bool:
            if cand_s in _GENERIC_STORE_TERMS or cand_s.endswith(
                ("门店", "网店", "巡店", "进店", "入店", "开店", "关店", "驻店", "探店")
            ):
                return True
            sm = _st_suffix_re.search(cand_s)
            if not sm:
                return False
            stem_s = cand_s[: -len(sm.group(1))]
            return (
                len(stem_s) < 2
                or stem_s in _generic_st_stems
                or bool(_GENERIC_STORE_STEM_RE.fullmatch(stem_s))
                or any(ch in _bad_stem_chars for ch in stem_s)
            )

        def _is_metric_or_generic_cand(cand_p: str) -> bool:
            c = cand_p.strip()
            if len(c) < 2 or c in _generic_prod_words or c in _generic_subjects:
                return True
            if re.search(
                r"(?:业务员|销售员|销售代表|团队|排行|排名|名次|人效|人员|员工|"
                r"时效|盘点|差异|履约|签收|配送|仓配|仓储|物流|发运|拣货|分拣|周转|账龄|投产|准时率|缺货率|"
                r"过期|临期|死货|缺货|断货|滞销|畅销|热销|积压|预警|高危|三因子|瀑布|安全带|资金|"
                r"上云|云端|离线|本机|本地|内网|外网|联网|积分|扣费|免费|模式|权限|视角|角色|"
                r"比起|相比|相较|较之|对比|对照|相对|参照|参考|基准|口径|"
                r"现在|目前|当前|眼下|今天|今日|昨天|昨日|前天|本月|当月|上月|今年|去年|最近|近期|本期|上期|当期|"
                r"对方|那边|这边|账上|账本|台账|系统|老板|财务|仓管|采购|供应商|厂家|品牌方|上游|下游|"
                r"刚才|上一条|上一轮|前面|上面|思路|接着|继续|顺着|展开|说说|讲讲|聊聊|"
                r"^(?:我|咱们?|我们)(?:不是|不想|不要|并没|没有|想|要)|"
                r"^(?:前台|后台|账面|实际|真实|综合|平均|日均|月均|店均|单均|人均|同期|同比|环比|"
                r"税前|税后|含税|未税|退前|退后|折前|折后|扣后|在途|在手|可用|可售|有效|正常|异常|常规|"
                r"临期|滞销|畅销|高毛利|低毛利|负毛利|倒挂|逾期|未结清|已核|未核)|"
                r"(?:客户|门店|终端|渠道|业态|品类|分类|大类|小类|单品|新品|老品|爆品|赠品|样品|"
                r"营业额|销售额|营收|利润|毛利|净利|净销|毛销|销量|退货|销退|库存|应收|应付|欠款|货款|账款|尾款|回款|收款|账期|欠条|费用|返利|成本)$|"
                r"(?:不是不想|不想|能否|能不能|可否|怎么|如何|怎样|如果|假如)|"
                r"(?:提高|提升|改善|拉升|扩大|优化|增加|减少|降低|控制|稳住|解决|分析|诊断|催收|追回|压降)$)",
                c,
            ):
                return True
            if c.startswith(("按", "按照", "依据")) or c.endswith(("按", "按照")):
                return True
            if _metric_coord_re.fullmatch(c) is not None:
                return True
            return c.endswith(("和", "与", "及", "跟")) and (
                _metric_coord_re.fullmatch(c[:-1].strip()) is not None
            )

        # 1) 门店维未命中澄清（即使本句已命中有效商品，也必须拦截未知门店；
        # 先剥离已知商品名与介词“在”）
        if not matched_stores and not is_store_reset:
            msg_for_store = clean_msg
            if named or categories:
                matched_p_rows = session.execute(
                    text("SELECT sku, name, base_category FROM std_products WHERE tenant_id = :t"),
                    {"t": viewer.tenant_id},
                ).all()
                for p_sku, p_name, p_cat in matched_p_rows:
                    if p_sku in named:
                        if p_name:
                            msg_for_store = msg_for_store.replace(str(p_name), " ")
                        if p_sku:
                            msg_for_store = msg_for_store.replace(str(p_sku), " ")
                    if p_cat and p_cat in categories:
                        msg_for_store = msg_for_store.replace(str(p_cat), " ")
            st_cand: str | None = None
            st_kind_zh = "门店"
            colon_st = re.search(
                r"(?:门店|客户)\s*[:：]\s*([\u4e00-\u9fa5A-Za-z0-9·_-]{2,18})",
                msg_for_store,
            )
            if colon_st:
                st_cand = colon_st.group(1)
            else:
                demo_st = re.search(
                    r"(?:^|[，,。？！、\s“\"「在于给到往向从把对和与及跟或]|"
                    r"帮我看看|帮我查一下|帮我查下|帮我看下|看看|看下|看一下|查一下|查下|查查|查询|查看|查|看|问一下|问下|问问)"
                    r"([\u4e00-\u9fa5A-Za-z0-9·_-]{2,14}?)"
                    r"(?:这家|这个|这位|那家|那个|该)(?:客户|门店|店)",
                    msg_for_store,
                )
                if demo_st:
                    cand_demo = _lead_verb_re.sub("", demo_st.group(1)).strip()
                    if (
                        len(cand_demo) >= 2
                        and not re.match(
                            r"^(?:仍是|还是|依然|依旧|原来|刚才?|上面|前面|上次|同一)",
                            cand_demo,
                        )
                        and not _is_generic_store_phrase(cand_demo)
                        and not _is_metric_or_generic_cand(cand_demo)
                        and cand_demo not in _generic_st_stems
                        and not any(ch in _bad_stem_chars for ch in cand_demo)
                    ):
                        st_cand = cand_demo
                        if demo_st.group(0).endswith("客户"):
                            st_kind_zh = "客户"
            if not st_cand:
                st_m = re.search(
                    rf"(?:^|[，,。？！、\s“\"「在于给到往向从把对和与及跟或])"
                    rf"([\u4e00-\u9fa5A-Za-z0-9·]{{2,16}}{_st_suffix_pat})"
                    r"(?!(?:渠道|业态|类型|客户群|系统))",
                    msg_for_store,
                )
                if st_m:
                    raw_st = st_m.group(1).strip()
                    if any(
                        prep in raw_st
                        for prep in ("在", "于", "给", "往", "向", "从", "和", "与", "及", "跟")
                    ):
                        raw_st = re.split(r"[在于给往向从和与及跟]", raw_st)[-1].strip()
                    raw_st = _lead_verb_re.sub("", raw_st).strip()
                    if not _is_generic_store_phrase(raw_st):
                        st_cand = raw_st
                if not st_cand:
                    loc_m = re.search(
                        r"在\s*([\u4e00-\u9fa5A-Za-z0-9·_-]{2,16}?)\s*"
                        r"(?:的(?:净?销售额?|净销|销量|销售额?|毛利|退货|库存|应收|欠款)|"
                        r"卖了?|销了?|销售|出了?|走了?|发了?|开了?)",
                        msg_for_store,
                    )
                    if loc_m:
                        cand_loc = _lead_verb_re.sub("", loc_m.group(1)).strip()
                        if (
                            cand_loc
                            and not _is_generic_store_phrase(cand_loc)
                            and not _is_metric_or_generic_cand(cand_loc)
                            and not any(
                                gw in cand_loc
                                for gw in (
                                    "电脑",
                                    "本机",
                                    "本地",
                                    "内网",
                                    "离线",
                                    "账本",
                                    "台账",
                                    "系统",
                                    "仓库",
                                    "库里",
                                    "主仓",
                                    "所有",
                                    "全部",
                                    "各家",
                                    "各个",
                                    "公司",
                                    "团队",
                                    "渠道",
                                )
                            )
                            and not any(ch in _bad_stem_chars for ch in cand_loc)
                        ):
                            st_cand = cand_loc
            if st_cand:
                return (
                    filters,
                    None,
                    f"未在当前账本中找到{st_kind_zh}「{st_cand}」，请核对{st_kind_zh}名称或编号后重试。",
                )

        # 2) 商品维未命中澄清（即使已命中有效门店、承接了旧范围或写了“全公司/所有门店”，
        # 也必须拦截未知商品）
        if not named and not categories and not is_product_reset:
            msg_no_store = clean_msg
            for _ck, st_nm in matched_stores:
                if st_nm:
                    msg_no_store = msg_no_store.replace(st_nm, " ")
                    msg_no_store = msg_no_store.replace(st_nm.replace("·", ""), " ")
            # 剥离指代门店前缀（如“那这家店的乌梅汤…”“仍是那家门店，…”“还是原来那个客户，…”）
            msg_no_store = re.sub(
                r"(?:^\s*(?:那|那么|另外|还有)\s*)?"
                r"(?:(?:仍是|还是|依然是|依旧是|就刚说的|刚才说的|刚说的)?(?:原来)?"
                r"(?:(?:同一家|还是这家|还是那家|这家|那家|这间|那间)(?:门店|店|超市|便利店|客户)?|"
                r"(?:同一|原|该|此|这个|那个)(?:门店|店|超市|便利店|客户)))(?:的)?[，,\s]*",
                " ",
                msg_no_store,
            )
            prod_cand: str | None = None
            sku_m = re.search(
                r"(?:SKU|sku)\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9_-]{1,31})"
                r"|(?<![A-Za-z0-9])((?:SKU|sku)-[A-Za-z0-9_-]{1,31})(?![A-Za-z0-9])"
                r"|(?:SKU|sku)\s+([A-Za-z0-9][A-Za-z0-9_-]{1,31})",
                msg_no_store,
            )
            if sku_m:
                prod_cand = sku_m.group(1) or sku_m.group(2) or sku_m.group(3)
            else:
                colon_prod = re.search(
                    r"(?:商品|单品|货品|产品|品项)\s*[:：]\s*([^\s，,。？！]{2,18})",
                    msg_no_store,
                )
                if colon_prod:
                    prod_cand = colon_prod.group(1)
                else:
                    prod_m = re.search(
                        r"(?:商品|单品|货品|产品|品项)"
                        r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14})"
                        r"(?=(?:的?(?:毛利一?|毛利率|利润率?|净利|利润|净销售额?|净销|销售额?|营业额|营收|销量|退货额?|"
                        r"销退率?|库存|进价|成本|单价|动销|铺货|应收账款|应收余额|应收|应付账款|应付|"
                        r"赊销(?:欠款|款|额|金额)?|赊欠(?:金额|额|款)?|赊账|挂账|账款|货款|尾款|欠款|欠账|欠钱|欠条|账期|催款|回款|收款)))",
                        msg_no_store,
                    )
                    if prod_m:
                        cand_p = prod_m.group(1).strip()
                        if not any(
                            ch in _bad_stem_chars for ch in cand_p
                        ) and not _is_metric_or_generic_cand(cand_p):
                            prod_cand = cand_p
                    if not prod_cand:
                        rem = re.sub(r"^[\s，,。：:的在里中]+", "", msg_no_store).strip()
                        if not re.match(
                            r"^(?:卖了?(?:多少|几)|卖出去(?:多少|几)|卖出(?:多少|几)|卖过|有卖过|卖得|销售了?(?:多少|几)|销了?(?:多少|几))",
                            rem,
                        ):
                            rem = re.sub(r"^(?:卖|销售)\s*", "", rem).strip()
                        rem = _lead_verb_re.sub("", rem).strip()
                        rem = re.sub(r"^[\s，,。：:的在里中]+", "", rem).strip()
                        # 2a-0) 显式范围限定：「只看玫瑰露，…」「只查玫瑰露，…」「单看乌梅汤…」
                        only_m = re.search(
                            r"(?:只看|只查|只算|只统计|单看|单查|仅看|仅查|光看|光查|针对|关于)\s*"
                            r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)"
                            r"(?:(?:这款|这个|那款)?(?:产品|商品|单品|品项|货品|货))?"
                            r"(?=[，,。？！\s]|的|$)",
                            msg_no_store,
                        )
                        if only_m:
                            cand_only = _lead_verb_re.sub("", only_m.group(1)).strip()
                            if (
                                not _is_metric_or_generic_cand(cand_only)
                                and not _is_generic_store_phrase(cand_only)
                                and not any(ch in _bad_stem_chars for ch in cand_only)
                            ):
                                prod_cand = cand_only
                        # 2a) 前置宾语与商品限定正向熔断：按子句核查，未建档商品一律澄清
                        _prod_scope_boundary_pat = (
                            r"(?:的|[，,\s]|"
                            r"(?:这款|这个|那款|那个|该|此|这|那)(?:产品|商品|单品|品项|货品|品|货|笔款?|单|批)|"
                            r"现在|目前|当前|最近|近期|今年|本月|上月|今天|昨天|在|里|上|那边|这边|对方|我们|咱们|公司|客户|门店|厂家|供应商|账上|账面|库里|"
                            r"还有|一共|总共|合计|累计|有(?:没有)?|没(?:有)?|曾(?:经)?|是否|能(?:不能|否)?|可(?:以|否)?|还(?:有|没|欠|差|剩|能|了)?|剩(?:下|余|多少)?|都|也|只|已经|已|未|"
                            r"净?销售额?|毛销售额?|净销|毛销|营收|营业额|毛利一?|毛利率|利润率?|净利|利润|"
                            r"退货|退单|退回|退了|退过|销退|进货|进过|进了|进价|拿货|拿过|采购|成本|单价|"
                            r"出货|出库|出了|出过|走了|发了|发货|发过|卖|好卖|不好卖|好不好卖|畅销|滞销|销|成交|开单|订单|动销|铺货|复购|库存|在库|临期|缺货|断货|"
                            r"应收|应付|赊销|赊账|赊欠|挂账|挂着|欠款|欠账|欠钱|欠不欠|欠条|欠了|欠过|赊了|挂了|差了|压了|压着|"
                            r"账款|货款|尾款|账期|账龄|回款|收款|收到|收回|催款|催收|结清|结了|结算|还钱|还清|逾期|坏账|赚了|亏了)"
                        )
                        _prod_scope_predicate_re = re.compile(
                            r"(?:净?销售额?|毛销售额?|净销|毛销|营收|营业额|毛利一?|毛利率|利润率?|净利|利润|"
                            r"退货|退单|退回|退了|退过货?|销退|进货|进过货|进了|拿货|拿过货|采购|进价|成本|单价|"
                            r"出货|出库|出了|出过(?:货|库)?|发了|发货|发过货|走了|卖了?|卖出去|卖出|卖过|卖得|好卖|不好卖|好不好卖|畅销|滞销|销了?|销售了?|销过|成交|"
                            r"动销|铺货|库存|在库|临期|缺货|断货|还剩|剩(?:下|余|多少)|(?:还)?有(?:没有|多少)?货|没货|这货|压了?(?:多少)?货|压货|"
                            r"应收|应付|赊销|赊账|赊欠|挂账|挂(?:着|了)|欠款|欠账|欠钱|欠不欠|欠条|欠(?:着|了|过|多少)?|欠.{0,6}钱|"
                            r"账款|货款|尾款|账龄|账期|回款|收款|收到钱|收回来|催款|催收|未结清|结清|还了|还钱|还清|"
                            r"压.{0,6}款|(?:账|款)还能收|逾期|坏账|赚了?多少|亏了?多少|客诉|投诉|报损|损耗|陈列)"
                            r"(?!(?:提升|策略|方案|培训|代表|人员|团队|部门))"
                        )
                        _prod_time_prefix_re = re.compile(
                            r"^(?:今天|今日|昨天|昨日|前天|本月|当月|这个月|这月|上月|上个月|本周|这周|上周|上星期|"
                            r"今年|去年|最近|近期|目前|现在|当前|眼下|本期|当期|上期|"
                            r"公司|全公司|咱们公司|我们公司|全盘|整体|全部|所有)[，,\s的]*"
                        )
                        _non_prod_topic_clause_re = re.compile(
                            r"(?:云|联网|外网|外传|外发|本机|本地|离线|内网|积分|扣分|扣费|付费|免费|润色|"
                            r"全公司|全盘|整体|总体|全部|所有|不限|切换|换个|换一|刚才|上面|上一|接上|顺着|沿用|照着|就着|延续|"
                            r"继续|接着|开始|另外|此外|还有|新问题|重新问|你好|您好|请问|谢谢|对比|相比|环比|同比|参照|基准|着看|"
                            r"话题|顺便|其实|总之|一般|通常|正常|平均|综合|讲真|说实话|老实说|"
                            r"打住|叫停|喊停|算了|免了|免谈|免提|拉倒|作罢|罢了|省了|费用|数据|销售|生意|门店|客户|利润|成本|"
                            r"[不没未别莫勿甭我你他她它咱这那哪谁啥怎为还也都很太更最先再就才只光单有是能可会要想定让给把被跟和与同对从在按比但而所因若如])"
                        )
                        _topic_follow_question_re = re.compile(
                            r"(?:多少|几|怎么|如何|怎样|多不多|高不高|好不好|有没有|还有|还欠|欠着|压了|客诉|[吗呢？?])"
                        )
                        qual_m = None
                        if not prod_cand:
                            raw_rem_cls = [
                                c.strip() for c in re.split(r"[，,；;。！？!\n]+", rem) if c.strip()
                            ]
                            merged_rem_cls: list[str] = []
                            idx_rc = 0
                            while idx_rc < len(raw_rem_cls):
                                cur_rc = raw_rem_cls[idx_rc]
                                cur_rc_norm = _lead_verb_re.sub("", cur_rc).strip()
                                keep_short_q = (
                                    "那",
                                    "这",
                                    "哪",
                                    "什",
                                    "怎",
                                    "还",
                                    "具体",
                                    "名单",
                                    "原因",
                                    "建议",
                                )
                                if not cur_rc_norm.startswith(keep_short_q):
                                    cur_rc_norm = re.sub(
                                        r"(?:的(?:情况|表现|数据)|呢|呀|啊|这块|这边)$",
                                        "",
                                        cur_rc_norm,
                                    ).strip()
                                has_topic_pron_tail = bool(
                                    re.search(
                                        r"(?:这款|这个|那款|那个|该|此)(?:产品|商品|单品|品项|货品|品|货)$",
                                        cur_rc,
                                    )
                                )
                                has_next_pron_head = (idx_rc + 1) < len(raw_rem_cls) and bool(
                                    re.match(
                                        r"^(?:这款|这个|那款|那个|该|此)(?:产品|商品|单品|品项|货品|品|货)",
                                        raw_rem_cls[idx_rc + 1],
                                    )
                                )
                                is_bare_prod_topic = (
                                    (idx_rc + 1) < len(raw_rem_cls)
                                    and 2 <= len(cur_rc_norm) <= 10
                                    and not _is_metric_or_generic_cand(cur_rc_norm)
                                    and not _is_generic_store_phrase(cur_rc_norm)
                                    and not any(ch in _bad_stem_chars for ch in cur_rc_norm)
                                    and not _prod_scope_predicate_re.search(cur_rc_norm)
                                    and (
                                        has_next_pron_head
                                        or (
                                            idx_rc == 0
                                            and not _non_prod_topic_clause_re.search(cur_rc_norm)
                                            and bool(
                                                _prod_scope_predicate_re.search(
                                                    raw_rem_cls[idx_rc + 1]
                                                )
                                                or _topic_follow_question_re.search(
                                                    raw_rem_cls[idx_rc + 1]
                                                )
                                            )
                                        )
                                    )
                                )
                                if (idx_rc + 1) < len(raw_rem_cls) and (
                                    has_topic_pron_tail or is_bare_prod_topic
                                ):
                                    if (
                                        idx_rc == 0
                                        and is_bare_prod_topic
                                        and not has_topic_pron_tail
                                    ):
                                        asked_rep_t = _extract_asked_rep_name(
                                            session, viewer.tenant_id, body.message
                                        )
                                        if not (
                                            asked_rep_t
                                            and (
                                                asked_rep_t in cur_rc_norm
                                                or cur_rc_norm in asked_rep_t
                                            )
                                        ):
                                            prod_cand = cur_rc_norm
                                            break
                                    topic_head = cur_rc if has_topic_pron_tail else cur_rc_norm
                                    merged_rem_cls.append(f"{topic_head} {raw_rem_cls[idx_rc + 1]}")
                                    idx_rc += 2
                                else:
                                    merged_rem_cls.append(cur_rc)
                                    idx_rc += 1
                            for rc_cl in merged_rem_cls:
                                rc_clean = _prod_time_prefix_re.sub(
                                    "", _lead_verb_re.sub("", rc_cl).strip()
                                ).strip()
                                if not rc_clean or not _prod_scope_predicate_re.search(rc_clean):
                                    continue
                                m_try = re.match(
                                    rf"^([\u4e00-\u9fa5A-Za-z0-9·-]{{2,14}}?)\s*(?={_prod_scope_boundary_pat})",
                                    rc_clean,
                                )
                                if m_try is not None:
                                    cand_try = _lead_verb_re.sub("", m_try.group(1)).strip()
                                    skip_pron = (
                                        "我",
                                        "你",
                                        "咱",
                                        "他",
                                        "她",
                                        "担心",
                                        "害怕",
                                        "觉得",
                                        "认为",
                                    )
                                    if cand_try.startswith(skip_pron):
                                        continue
                                    qual_m = m_try
                                    break
                        if qual_m:
                            cand_q = _lead_verb_re.sub("", qual_m.group(1)).strip()
                            asked_rep_q = _extract_asked_rep_name(
                                session, viewer.tenant_id, body.message
                            )
                            if (
                                not _is_metric_or_generic_cand(cand_q)
                                and not (
                                    asked_rep_q and (asked_rep_q in cand_q or cand_q in asked_rep_q)
                                )
                                and not cand_q.endswith(
                                    (
                                        "日",
                                        "月",
                                        "年",
                                        "天",
                                        "周",
                                        "时间",
                                        "渠道",
                                        "业态",
                                        "门店",
                                        "客户",
                                        "商品",
                                        "产品",
                                        "团队",
                                        "公司",
                                        "片区",
                                        "区域",
                                        "情况",
                                        "数据",
                                    )
                                )
                                and not _is_generic_store_phrase(cand_q)
                                and not any(ch in _bad_stem_chars for ch in cand_q)
                            ):
                                prod_cand = cand_q
                        # 2b) 动宾后置与判断句：「卖出去多少乌梅汤？」「应收款有多少是玫瑰露的？」
                        if not prod_cand:
                            post_vo = (
                                re.search(
                                    r"(?:(?:有(?:没有)?|曾)?(?:卖出去|卖出|卖了|销售了|销了|走了|出了|出库|发了|发货|进了|退回(?:来)?|退了)"
                                    r"(?:多少|几)"
                                    r"|(?:有(?:没有)?|曾)?(?:卖过|销售过|出过|进过|退过)(?:多少|几)?)"
                                    r"(?:箱|件|瓶|包|盒|袋|提|罐|桶|听|条)?\s*"
                                    r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)"
                                    r"(?:吗|呢|呀|啊|吧|么|没有)?[？?。！!\s]*$",
                                    rem,
                                )
                                or re.search(
                                    r"(?:还有|有|欠|赊|差)?(?:多少|几笔?)\s*"
                                    r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)"
                                    r"的(?:应收账款|应收余额|应收款?|应付账款|赊销(?:欠款|款|额|金额)?|赊欠(?:金额|额|款)?|赊账|挂账|欠款额?|欠款|欠账|账款|货款|尾款|未收|回款)",
                                    msg_no_store,
                                )
                                or re.search(
                                    r"(?:应收账款|应收余额|应收款?|应付账款|赊销(?:欠款|款|额|金额)?|赊欠(?:金额|额|款)?|赊账|挂账|欠款额?|欠款|欠账|账款|货款|尾款|毛利一?|退货额?|销退|净?销售额?|销量)"
                                    r"[^，,。？！]{0,10}?(?:是|属于)\s*"
                                    r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)"
                                    r"的(?:吗|呢|呀|啊|么)?[？?。！!\s]*$",
                                    msg_no_store,
                                )
                            )
                            if post_vo:
                                cand_vo = _lead_verb_re.sub("", post_vo.group(1)).strip()
                                if (
                                    not _is_metric_or_generic_cand(cand_vo)
                                    and not cand_vo.startswith(("多少", "几"))
                                    and not cand_vo.endswith(
                                        (
                                            "钱",
                                            "元",
                                            "块",
                                            "万",
                                            "单",
                                            "箱",
                                            "件",
                                            "瓶",
                                            "包",
                                            "盒",
                                            "袋",
                                            "提",
                                            "罐",
                                            "桶",
                                            "听",
                                            "条",
                                            "次",
                                            "家",
                                        )
                                    )
                                    and not any(ch in _bad_stem_chars for ch in cand_vo)
                                ):
                                    prod_cand = cand_vo
                        # 2c) 显式换品短问：「那换个品，青梅汁呢」「这家店改成桂圆露呢？」
                        if not prod_cand and is_explicit_prod_switch:
                            sw_p = re.search(
                                r"(?:换个|换一款|换一个|另查|改查|换成|改成|改为|换为|换查|改看|换看)"
                                r"(?:品|商品|单品|货品|产品|品项)?[，,：:\s]*"
                                r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)"
                                r"(?:呢|吗|呀|啊|怎么样|如何)?[？?。！!\s]*$",
                                msg_no_store,
                            )
                            if sw_p:
                                cand_sw = _lead_verb_re.sub("", sw_p.group(1)).strip()
                                if not _is_metric_or_generic_cand(cand_sw) and not any(
                                    ch in _bad_stem_chars for ch in cand_sw
                                ):
                                    prod_cand = cand_sw
            if prod_cand and not _is_metric_or_generic_cand(prod_cand):
                # 无门店上下文时同样返回未知商品提示，严禁吞掉未知条件退回全盘汇总
                return (
                    filters,
                    None,
                    f"未在当前账本中找到商品「{prod_cand}」，请核对商品名称或 SKU 编码后重试。",
                )

        # 3) 属格主语与短切换追问（「X的净销/应收…」「那黑糖麻花呢？」「改查乌梅汤呢？」）：
        #    显式出现的新未知对象必须澄清，严禁沿用上一轮旧商品或旧门店键
        if not named and not categories and not matched_stores and not is_product_reset:
            subj_cand: str | None = None
            poss_m = re.search(
                r"(?:^|[，,。？！\s“\"「])([\u4e00-\u9fa5A-Za-z0-9·]{2,16})"
                r"的(?:净?销售额?|净销|营业额|营收|毛利一?|毛利率|利润率?|净利|利润|退货额?|销退率?|进货额?|销量|动销|库存|应收账款|应收余额|应收|欠款|欠条|账款|货款|尾款|账期|回款|收款)",
                clean_msg,
            )
            if poss_m:
                subj_cand = _lead_verb_re.sub("", poss_m.group(1)).strip()
            else:
                sw_m = re.match(
                    r"^\s*(?:改查|换成|换查|改看|换看|查查|再查|那查|那)\s*"
                    r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)\s*"
                    r"(?:呢|吗|呀|啊|怎么样|如何)?[？?。！!\s]*$",
                    clean_msg,
                )
                if sw_m:
                    raw_sw = _lead_verb_re.sub("", sw_m.group(1)).strip()
                    if raw_sw not in _advisor_router._SHORT_FOLLOWUP_CUES:
                        subj_cand = raw_sw
            if subj_cand:
                asked_rep = _extract_asked_rep_name(session, viewer.tenant_id, body.message)
                if (
                    not _is_metric_or_generic_cand(subj_cand)
                    and not (asked_rep and (asked_rep in subj_cand or subj_cand in asked_rep))
                    and not any(
                        kw in subj_cand
                        for kw in (
                            "继续",
                            "刚才",
                            "上面",
                            "原因",
                            "建议",
                            "为什么",
                            "为啥",
                            "怎么",
                            "风险",
                            "预警",
                            "待办",
                            "走势",
                            "趋势",
                            "排行",
                            "排名",
                            "体检",
                        )
                    )
                    and not subj_cand.endswith(
                        (
                            "日",
                            "月",
                            "年",
                            "天",
                            "周",
                            "渠道",
                            "业态",
                            "门店",
                            "客户",
                            "商品",
                            "产品",
                            "团队",
                            "公司",
                            "片区",
                            "区域",
                            "情况",
                            "数据",
                        )
                    )
                    and not _is_generic_store_phrase(subj_cand)
                    and not any(ch in _bad_stem_chars for ch in subj_cand)
                ):
                    return (
                        filters,
                        None,
                        f"未在当前账本中找到「{subj_cand}」对应的门店或商品，请核对名称或编号后重试。",
                    )

        # 4) 传入或继承的 store_key（含双店对比）一律按本轮身份与 RLS 重新核验可见性与归属
        store_keys_to_check: list[str] = []
        if filters.store_key:
            store_keys_to_check.append(filters.store_key)
        if filters.compare_targets and filters.compare_targets[0] == "store":
            store_keys_to_check.extend(filters.compare_targets[1])
        for sk_chk in store_keys_to_check:
            visible_store = bool(
                session.scalar(
                    text(
                        "SELECT 1 FROM v_canonical_customers"
                        " WHERE tenant_id = :t AND canonical_key = :skey LIMIT 1"
                    ),
                    {"t": viewer.tenant_id, "skey": sk_chk},
                )
            )
            if not visible_store:
                return (
                    filters,
                    None,
                    "当前权限下没有可见门店与传入范围匹配，请重新指定要查询的门店。",
                )
            if viewer.role == "sales":
                in_rep_scope = bool(
                    session.scalar(
                        text(
                            """
                            SELECT 1
                              FROM v_canonical_customers v
                              JOIN std_assignments a
                                ON a.tenant_id = v.tenant_id AND a.customer_id = v.customer_id
                             WHERE v.tenant_id = :t
                               AND v.canonical_key = :skey
                               AND a.rep_user_id = :uid
                               AND a.assignment_source IN ('erp_master', 'admin_grant')
                               AND a.valid_from <= (
                                   CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai'
                               )::date
                               AND (
                                   a.valid_to IS NULL
                                   OR a.valid_to >= (
                                       CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai'
                                   )::date
                               )
                             LIMIT 1
                            """
                        ),
                        {"t": viewer.tenant_id, "skey": sk_chk, "uid": viewer.user_id},
                    )
                )
                if not in_rep_scope:
                    return (
                        filters,
                        None,
                        "该门店不在你当前账号的授权负责范围内，按行级权限无法查看其交易数据；"
                        "如需核对请由管理账号查询，或查询你本人负责门店的数据。",
                    )

        if filters.store_key and turn.effective_intent in {"expenses", "alerts"}:
            return (
                filters,
                None,
                "当前费用/应收与经营预警口径暂不支持按单个门店单独筛选，请清除门店范围后查全盘汇总，或直接问该门店的销售额、毛利或断单原因。",
            )
    return filters, filters.store_key, ""


def _append_distill_tab(boot: BootstrapResponse, session: Session, viewer: ViewerContext) -> None:
    """bootstrap 页签清单按 TAB_ROLES 暴露「商圈洞察」，排在商品视角之后。"""
    if any(tab.id == DISTILL_TAB_ID for tab in boot.tabs):
        return
    tab = TabDescriptor(
        id=DISTILL_TAB_ID,
        title=DISTILL_TAB_TITLE,
        stage="L2",
        status=probe_distill_tab_status(session, viewer),
    )
    anchor = next((i for i, item in enumerate(boot.tabs) if item.id == "products"), None)
    boot.tabs.insert(anchor + 1 if anchor is not None else len(boot.tabs), tab)


def build_cockpit_router(
    *,
    config_dir: Path | None = None,
    local_identity: tuple[str, str, str] | None = None,
) -> APIRouter:
    """构建驾驶舱静态入口与只读/受控交互 JSON API 路由器。"""
    router = APIRouter()
    _lock_daily_cap = _cloud_advisor.lock_and_verify_daily_credit_headroom

    _BASIC_CHALLENGE = {"WWW-Authenticate": 'Basic realm="ShangmaoBot"'}

    def _needs_basic_challenge(
        request: Request,
        credentials: LocalCredentials,
        *,
        demo: int,
        local: int,
    ) -> bool:
        if local and local_identity and not credentials:
            return True
        try:
            viewer = try_resolve_viewer(request, demo, credentials, local_identity)
        except HTTPException as exc:
            # 浏览器自动填充了同主机其他端口的旧 Basic 口令或输错口令时，
            # HTML 入口页应按 RFC 7617 重新返回 401 Basic 弹窗，避免用户卡死在 403 JSON。
            if (
                exc.status_code == 403
                and exc.detail == "本机工作台身份验证失败"
                and credentials is not None
                and local_identity is not None
            ):
                return True
            raise
        return bool(viewer is None and local_identity and not demo)

    @router.get("/cockpit", response_class=HTMLResponse)
    def cockpit_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
        desktop: int = 0,
    ) -> Response:
        if not desktop and is_mobile_user_agent(request.headers.get("User-Agent", "")):
            m_params: list[str] = []
            if demo == 1:
                m_params.append("demo=1")
            if local == 1:
                m_params.append("local=1")
            target = f"/m?{'&'.join(m_params)}" if m_params else "/m"
            return RedirectResponse(
                url=target,
                status_code=302,
                headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"},
            )
        if _needs_basic_challenge(request, credentials, demo=demo, local=local):
            raise HTTPException(401, "输入本机工作台账号与口令", headers=_BASIC_CHALLENGE)
        if needs_login_redirect(request, credentials, local_identity, demo=demo):
            return build_login_redirect(request, fallback_path="/cockpit")
        html = inject_cockpit_asset_versions(
            inject_agpl_footer((_STATIC_COCKPIT / "index.html").read_text(encoding="utf-8"))
        )
        return HTMLResponse(content=html, headers=dict(COCKPIT_HTML_CACHE_HEADERS))

    def _serve_mobile_shell(
        request: Request,
        credentials: LocalCredentials,
        *,
        demo: int,
        local: int,
        redirect_to_root: bool,
    ) -> Response:
        # RFC 7617 Basic Auth 保护空间按路径父目录生效：未带凭据访问 /cockpit/m 时
        # 若原地 401，浏览器仅在 /cockpit/ 缓存凭据，随后调用 /api/workbench/* 会 403。
        # 先 302 到根路径层级 /m 完成 401 鉴权，即可覆盖 "/" 下全部 API 与 /d/* 短链。
        if _needs_basic_challenge(request, credentials, demo=demo, local=local):
            if redirect_to_root:
                target = "/m?local=1" if local else "/m"
                return RedirectResponse(
                    url=target,
                    status_code=302,
                    headers={"Cache-Control": "no-store"},
                )
            raise HTTPException(401, "输入本机工作台账号与口令", headers=_BASIC_CHALLENGE)
        if needs_login_redirect(request, credentials, local_identity, demo=demo):
            return build_login_redirect(request, fallback_path="/m")
        html = inject_cockpit_asset_versions(
            inject_agpl_footer(
                (_STATIC_COCKPIT / "mobile" / "index.html").read_text(encoding="utf-8")
            )
        )
        return HTMLResponse(content=html, headers=dict(COCKPIT_HTML_CACHE_HEADERS))

    @router.get("/m", response_class=HTMLResponse)
    def cockpit_mobile_root_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
    ) -> Response:
        return _serve_mobile_shell(
            request, credentials, demo=demo, local=local, redirect_to_root=False
        )

    @router.get("/cockpit/m", response_class=HTMLResponse)
    def cockpit_mobile_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
    ) -> Response:
        return _serve_mobile_shell(
            request, credentials, demo=demo, local=local, redirect_to_root=True
        )

    @router.get("/api/workbench/bootstrap", response_model=BootstrapResponse)
    def api_bootstrap(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> BootstrapResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            boot = query_bootstrap(session, viewer)
            # 只读访问令牌标记随 bootstrap 下发，前端据此禁用写按钮（与 require_not_demo 同口径）
            boot = boot.model_copy(update={"read_only_token": viewer.read_only_token})
            if viewer.role in TAB_ROLES[DISTILL_TAB_ID]:
                _append_distill_tab(boot, session, viewer)
            return boot

    def _resolve_from_query(
        session: object, viewer: object, raw: dict[str, str | None]
    ) -> CockpitFilters:
        assert isinstance(session, Session)
        assert isinstance(viewer, ViewerContext)
        ps_raw = raw["period_start"]
        pe_raw = raw["period_end"]
        if bool(ps_raw) != bool(pe_raw):
            raise HTTPException(422, "period_start 与 period_end 必须成对传入")
        if ps_raw and pe_raw and date.fromisoformat(ps_raw) >= date.fromisoformat(pe_raw):
            raise HTTPException(422, "period_start 必须早于 period_end")
        dim_as_of: Literal["event_date", "current"] = (
            "current" if raw["dimension_as_of"] == "current" else "event_date"
        )
        filters = resolve_filters(
            session,
            viewer,
            period_start=ps_raw,
            period_end=pe_raw,
            preset=raw["preset"],
            as_of_date=raw["as_of_date"],
            dim_key=raw["dim_key"],
            dim_node=raw["dim_node"],
            dimension_as_of=dim_as_of,
            warehouse=raw["warehouse"],
            sku=raw["sku"],
            category=raw["category"],
        )
        ps_d = date.fromisoformat(filters.period_start)
        pe_d = date.fromisoformat(filters.period_end)
        as_of_d = date.fromisoformat(filters.as_of_date)
        if ps_d >= pe_d:
            raise HTTPException(422, "period_start 必须早于 period_end")
        if not (ps_d <= as_of_d < pe_d):
            raise HTTPException(422, "as_of_date 必须落在 [period_start, period_end) 期间内")
        return filters

    def _apply_demo_role_focus(viewer: ViewerContext, demo_role_focus: str | None) -> ViewerContext:
        if viewer.is_demo and demo_role_focus:
            return replace(viewer, role=demo_role_focus)
        return viewer

    @router.get("/api/workbench/overview", response_model=TabEnvelope)
    def api_overview(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["overview"], label="经营总览")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_overview(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/weekly", response_model=TabEnvelope)
    def api_weekly(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["weekly"], label="周度看板")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_weekly(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/operations", response_model=TabEnvelope)
    def api_operations(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["operations"], label="运营视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_operations(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/products", response_model=TabEnvelope)
    def api_products(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["products"], label="商品视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_products(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/efficiency", response_model=TabEnvelope)
    def api_efficiency(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["efficiency"], label="人效视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_efficiency(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/data-ontology", response_model=TabEnvelope)
    def api_data_ontology(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["data-ontology"], label="数据接入与本体")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_data_ontology(
                session,
                viewer,
                _resolve_from_query(session, viewer, f),
                config_dir=config_dir,
            )

    @router.get("/api/workbench/finance", response_model=TabEnvelope)
    def api_finance(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["finance"], label="财务视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_finance(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/procurement", response_model=TabEnvelope)
    def api_procurement(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["procurement"], label="采购与库存健康")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            envelope = query_procurement(session, viewer, _resolve_from_query(session, viewer, f))
            if viewer.role not in SCM_COST_ROLES:
                hits = contains_sensitive_keys(envelope.model_dump(), viewer.role)
                if hits:
                    raise HTTPException(
                        500,
                        f"采购视图权限守卫拦截敏感字段（{viewer.role}）：{hits}",
                    )
            return envelope

    @router.get("/api/workbench/fulfillment", response_model=TabEnvelope)
    def api_fulfillment(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["fulfillment"], label="仓配履约与盘点")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_fulfillment(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/expenses-roi", response_model=TabEnvelope)
    def api_expenses_roi(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["expenses-roi"], label="费用与投产")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_expenses_roi(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/alerts")
    def api_alert_radar(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        gift_margin_page: int | None = Query(default=None, ge=1, le=1_000_000),
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="经营预警雷达")
        # 仅演示模式允许切换演示岗位焦点；正式企业模式严格锁死服务端认证角色
        eff_viewer = (
            replace(viewer, role=demo_role_focus)
            if (viewer.is_demo and demo_role_focus)
            else viewer
        )
        with http_readonly_rls_session(
            eff_viewer.tenant_id,
            eff_viewer.user_id,
            eff_viewer.role,
            engine=app_engine(),
        ) as session:
            filters = _resolve_from_query(session, eff_viewer, f)
            radar = query_alert_radar(session, eff_viewer, filters, config_dir=config_dir)
            if gift_margin_page is not None:
                gift = query_gift_margin(session, eff_viewer, filters, page=gift_margin_page)
                if gift is not None:
                    radar["gift_margin"] = gift
            return radar

    @router.post("/api/workbench/alerts/action")
    def api_alert_radar_action(
        request: Request,
        credentials: LocalCredentials,
        body: AlertActionRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="预警闭环处置")
        require_roles(viewer, STAFF_ROLE_SET, label="预警闭环处置")
        require_same_origin(request, require_csrf_header=True)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                res = execute_alert_action(
                    session,
                    viewer,
                    alert_key=body.alert_key,
                    action=body.action,
                    entity_type=body.entity_type,
                    entity_key=body.entity_key,
                    assignee=body.assignee,
                    note=body.note,
                    suppress_days=body.suppress_days,
                    as_of_date=body.as_of_date,
                    reclassify_stage=body.reclassify_stage,
                    config_dir=config_dir,
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            with contextlib.suppress(Exception), session.begin_nested():
                _cloud_advisor.invalidate_cloud_advisor_cache(session, tenant_id=viewer.tenant_id)
            return res

    @router.get("/api/workbench/detail-link", response_model=DetailLinkResponse)
    def api_detail_link(
        request: Request,
        credentials: LocalCredentials,
        doc_ref: str = Query(min_length=3),
        demo: int = 0,
    ) -> DetailLinkResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                url = issue_detail_link(session, viewer, doc_ref)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            except PermissionError as exc:
                raise HTTPException(404, str(exc)) from None
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            except LinkSecretNotConfiguredError:
                raise HTTPException(
                    503,
                    "电子回单签名密钥未配置，请管理员在本机运行 smb setup-security 完成初始化",
                ) from None
        return DetailLinkResponse(doc_ref=doc_ref, detail_url=url)

    # ── WO-28C 轻交互本体闭环与波动归因 ──

    @router.get("/api/workbench/ontology/quarantine")
    def api_quarantine(
        request: Request,
        credentials: LocalCredentials,
        status: str = "pending",
        limit: int = Query(default=50, ge=1, le=200),
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="挂起区样本")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_quarantine(session, viewer, status=status, limit=limit)

    @router.get("/api/workbench/ontology/discover")
    def api_discover(
        request: Request,
        credentials: LocalCredentials,
        focus: Literal["quarantine", "merges", "links", "parties"] | None = None,
        limit: int = Query(default=10, ge=1, le=50),
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="本体规则发现")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_discover(session, viewer, focus=focus, limit=limit)

    @router.post("/api/workbench/ontology/preview-rule")
    def api_preview_rule(
        request: Request,
        credentials: LocalCredentials,
        body: PreviewRuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="规则预演")
        require_roles(viewer, STAFF_ROLE_SET, label="规则预演")
        require_same_origin(request, require_csrf_header=True)
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return query_preview_rule(session, viewer, body)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.post("/api/workbench/ontology/confirm-rule")
    def api_confirm_rule(
        request: Request,
        credentials: LocalCredentials,
        body: ConfirmRuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_confirm_rule(session, viewer, config_dir, body)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.post("/api/workbench/ontology/revoke-rule")
    def api_revoke_rule(
        request: Request,
        credentials: LocalCredentials,
        body: RevokeRuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_revoke_rule(session, viewer, config_dir, body)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.post("/api/workbench/ontology/replay-quarantine")
    def api_replay_quarantine(
        request: Request,
        credentials: LocalCredentials,
        body: ReplayQuarantineRequest | None = None,
        demo: int = 0,
    ) -> dict[str, Any]:
        _ = body
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_replay_quarantine(session, viewer, config_dir=config_dir)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.get("/api/workbench/attribution")
    def api_attribution(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        current_start: date | None = None,
        current_end: date | None = None,
        baseline_start: date | None = None,
        baseline_end: date | None = None,
        store_key: str | None = Query(default=None, max_length=256),
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, ALL_ROLES, label="波动归因")
        if bool(current_start) != bool(current_end):
            raise HTTPException(422, "current_start 与 current_end 必须成对传入")
        if bool(baseline_start) != bool(baseline_end):
            raise HTTPException(422, "baseline_start 与 baseline_end 必须成对传入")
        if current_start and current_end and current_start >= current_end:
            raise HTTPException(422, "current_start 必须早于 current_end")
        if baseline_start and baseline_end and baseline_start >= baseline_end:
            raise HTTPException(422, "baseline_start 必须早于 baseline_end")
        if (
            baseline_start
            and baseline_end
            and current_start
            and current_end
            and baseline_end > current_start
        ):
            raise HTTPException(422, "baseline 期间必须早于且不与 current 期间重叠")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            resolved_filters = _resolve_from_query(session, viewer, f)
            eff_cs_dt = (
                current_start
                if current_start is not None
                else date.fromisoformat(resolved_filters.period_start)
            )
            eff_ce_dt = (
                current_end
                if current_end is not None
                else date.fromisoformat(resolved_filters.period_end)
            )
            if resolved_filters.as_of_date:
                ceil_end_dt = date.fromisoformat(resolved_filters.as_of_date) + timedelta(days=1)
                if current_end is not None and current_end > ceil_end_dt:
                    raise HTTPException(
                        422,
                        f"current_end 不能超过当前账本截数日上界 {ceil_end_dt.isoformat()}",
                    )
                if baseline_end is not None and baseline_end > ceil_end_dt:
                    raise HTTPException(
                        422,
                        f"baseline_end 不能超过当前账本截数日上界 {ceil_end_dt.isoformat()}",
                    )
                eff_ce_dt = min(eff_ce_dt, ceil_end_dt)
            if eff_cs_dt >= eff_ce_dt:
                raise HTTPException(422, "current 有效统计区间为空或超过当前截数日")
            if baseline_start is not None and baseline_end is not None:
                if baseline_start >= baseline_end:
                    raise HTTPException(422, "baseline_start 必须早于 baseline_end")
                if baseline_end > eff_cs_dt:
                    raise HTTPException(422, "baseline 期间必须早于且不与 current 期间重叠")
            if store_key is not None:
                clean_skey = store_key.strip()
                if not clean_skey:
                    raise HTTPException(422, "store_key 不能为空")
                visible_store = bool(
                    session.scalar(
                        text(
                            "SELECT 1 FROM v_canonical_customers"
                            " WHERE tenant_id = :t AND canonical_key = :skey LIMIT 1"
                        ),
                        {"t": viewer.tenant_id, "skey": clean_skey},
                    )
                )
                if not visible_store:
                    raise HTTPException(404, "当前权限下没有可见门店与传入范围匹配")
                if viewer.role == "sales":
                    in_rep_scope = bool(
                        session.scalar(
                            text(
                                """
                                SELECT 1
                                  FROM v_canonical_customers v
                                  JOIN std_assignments a
                                    ON a.tenant_id = v.tenant_id AND a.customer_id = v.customer_id
                                 WHERE v.tenant_id = :t
                                   AND v.canonical_key = :skey
                                   AND a.rep_user_id = :uid
                                   AND a.assignment_source IN ('erp_master', 'admin_grant')
                                   AND a.valid_from <= (
                                       CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai'
                                   )::date
                                   AND (
                                       a.valid_to IS NULL
                                       OR a.valid_to >= (
                                           CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai'
                                       )::date
                                   )
                                 LIMIT 1
                                """
                            ),
                            {"t": viewer.tenant_id, "skey": clean_skey, "uid": viewer.user_id},
                        )
                    )
                    if not in_rep_scope:
                        raise HTTPException(403, "该门店不在当前账号授权负责范围内")
                resolved_filters = replace(resolved_filters, store_key=clean_skey)
            try:
                return query_attribution(
                    session,
                    viewer,
                    resolved_filters,
                    current_start=current_start.isoformat() if current_start else None,
                    current_end=current_end.isoformat() if current_end else None,
                    baseline_start=baseline_start.isoformat() if baseline_start else None,
                    baseline_end=baseline_end.isoformat() if baseline_end else None,
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    def _advisor_chat_impl(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        f: FilterDep,
        body: AdvisorChatRequest,
        demo: int = 0,
        *,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
        allow_harness: bool = True,
        slot_preheld: bool = False,
        request_context: _AdvisorRequestContext | None = None,
    ) -> AdvisorChatResponse:
        """参谋问答实现：同步 /chat 与流式 /chat/stream 共用同一条鉴权、限流与路由链路。

        - `event_sink`：非空时把 Harness 的 status / tool_start / tool_done 事件实时推给 SSE；
        - `allow_harness`：是否允许 Pure Harness 候选；页面过期由 Pure 分支零外发提示刷新；
        - `slot_preheld`：流式入口已提前占用 advisor_request_slot（保证限流能返回真实 429）。
        """
        request_context = request_context or _AdvisorRequestContext(
            timeout_seconds=_advisor_harness.HARNESS_TOTAL_DEADLINE_SECONDS
        )
        request_context.check()
        cached_viewer_state = getattr(getattr(request, "state", None), "_smb_resolved_viewer", None)
        if (
            isinstance(cached_viewer_state, tuple)
            and len(cached_viewer_state) == 2
            and isinstance(cached_viewer_state[0], ViewerContext)
            and cached_viewer_state[1] == demo
        ):
            viewer = cached_viewer_state[0]
        else:
            viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="啄客AI 参谋问答")
        require_same_origin(request, require_csrf_header=True)
        # 演示模式下允许通过 role_lens 或 demo_role_focus 切换体验岗位；
        # 正式企业模式下仅 boss/admin 可单向向下切换角色视角，非老板岗位切换一律 403
        if viewer.is_demo:
            req_demo_role = body.role_lens or body.demo_role_focus
            lens_switched = bool(req_demo_role and req_demo_role != viewer.role)
            eff_viewer = replace(viewer, role=req_demo_role) if req_demo_role else viewer
            rls_role = (
                viewer.role if (lens_switched and eff_viewer.role == "sales") else eff_viewer.role
            )
        else:
            try:
                eff_lens, lens_switched = resolve_effective_role_lens(viewer.role, body.role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            eff_viewer = replace(viewer, role=eff_lens) if lens_switched else viewer
            rls_role = viewer.role

        client_ip = request.client.host if request.client else "unknown"
        t0 = time.monotonic()
        # B2.1：纯假设/虚构或明示「不查询真实账本」题在进库前直接确定性处理，
        # 零数据库账本读取、零日期/实体误拦截、零外部模型扣费。
        if _advisor_router.is_fictional_no_ledger_request(body.message):
            response.headers["Cache-Control"] = "no-store"
            return build_fictional_no_ledger_response(body.message, eff_viewer.role)

        def _try_pure_harness_turn() -> AdvisorChatResponse | None:
            channel = body.advisor_channel
            harness_cfg = _advisor_harness.load_harness_settings(eff_viewer.tenant_id, config_dir)
            utterance = _advisor_router.evaluate_utterance_channel_directives(body.message)
            candidate = bool(
                allow_harness
                and harness_cfg.enabled
                and harness_cfg.plaintext_consent
                and channel in {"auto", "byok"}
                and body.trigger_source != "user_confirmed"
                and str(body.message or "").strip()
                and not body.forbid_remote
                and not utterance.forbid_remote
                and not eff_viewer.is_demo
                and not eff_viewer.read_only_token
                and eff_viewer.auth_method == "session"
                and not lens_switched
                and eff_viewer.role != "sales"
            )
            if not candidate:
                return None
            pure_slot = (
                contextlib.nullcontext()
                if slot_preheld
                else advisor_request_slot(eff_viewer.tenant_id, eff_viewer.user_id, client_ip)
            )

            def _load_pure_inputs() -> tuple[Any, CockpitFilters, Any, Any, str] | None:
                timeout_ms = _compute_positive_statement_timeout_ms(
                    request_context, ADVISOR_STATEMENT_TIMEOUT_MS
                )
                with rls_session(
                    eff_viewer.tenant_id,
                    eff_viewer.user_id,
                    rls_role,
                    engine=app_engine(),
                    read_only=True,
                    statement_timeout_ms=timeout_ms,
                ) as session:
                    adv_cfg = _cloud_advisor.load_cloud_advisor_config(
                        session, eff_viewer.tenant_id
                    )
                    preflight_ok, _preflight_code = _advisor_harness.evaluate_harness_preflight(
                        viewer=eff_viewer,
                        authenticated_role=viewer.role,
                        lens_switched=lens_switched,
                        cfg=adv_cfg,
                        harness_cfg=harness_cfg,
                        config_dir=config_dir,
                    )
                    if not preflight_ok:
                        return None
                    preflight_req_id = str(body.request_id or id(request))
                    preflight_token = _advisor_harness._issue_preflight_token(
                        request_id=preflight_req_id,
                        viewer=eff_viewer,
                        authenticated_role=viewer.role,
                        lens_switched=lens_switched,
                        cfg=adv_cfg,
                        harness_cfg=harness_cfg,
                        config_dir=config_dir,
                    )
                    top_resolved = _resolve_from_query(session, eff_viewer, f)
                    hydrated = hydrate_advisor_knowledge(
                        session,
                        tenant_id=eff_viewer.tenant_id,
                        role=eff_viewer.role,
                        intent="overview",
                        as_of_date=date.fromisoformat(top_resolved.as_of_date),
                        engine_mode="byok_harness",
                        config_dir=config_dir,
                    )
                return adv_cfg, top_resolved, hydrated, preflight_token, preflight_req_id

            with pure_slot:
                loaded = request_context.run(_load_pure_inputs)
                if loaded is None:
                    return None
                adv_cfg, top_resolved, hydrated, preflight_token, preflight_req_id = loaded
                harness_scope = {
                    key: value
                    for key, value in {
                        "period_start": top_resolved.period_start,
                        "period_end": top_resolved.period_end,
                        "as_of_date": top_resolved.as_of_date,
                        "sku": top_resolved.sku,
                        "category": top_resolved.category,
                        "warehouse": top_resolved.warehouse,
                        "dim_key": top_resolved.dim_key,
                        "dim_node": top_resolved.dim_node,
                    }.items()
                    if value
                }
                pure_skeleton = AdvisorChatResponse(
                    intent="harness_chat",
                    intent_label="啄客AI 参谋",
                    engine_mode="byok_harness",
                    role=eff_viewer.role,
                    role_label=_ROLE_LABELS.get(eff_viewer.role, ""),
                    reply="",
                    disclosure=f"账本有效截至 {top_resolved.as_of_date}",
                    role_ontology_id=hydrated.ontology.role_id,
                    role_title=hydrated.ontology.title,
                    role_stance=hydrated.ontology.stance,
                    role_boundaries=list(hydrated.ontology.mandate.forbidden_actions),
                    route_decision="local_free",
                )
                object.__setattr__(
                    pure_skeleton,
                    "_authoritative_company_rules",
                    tuple(hydrated.authoritative_company_rules),
                )
                raw_build = str(request.headers.get(COCKPIT_BUILD_HEADER) or "").strip()
                if not is_cockpit_build_current(raw_build or None):
                    expected_build = get_cockpit_build_hash()
                    response.headers[COCKPIT_ASSETS_STALE_HEADER] = "1"
                    response.headers[COCKPIT_BUILD_EXPECTED_HEADER] = expected_build
                    response.headers["Cache-Control"] = "no-store"
                    return pure_skeleton.model_copy(
                        update={
                            "reply": (
                                "检测到当前浏览器缓存了旧版页面资源，请按 Ctrl+F5 "
                                "（或 Cmd+Shift+R）刷新页面后继续对话。"
                            ),
                            "cloud_cta": {
                                "kind": "client_assets_stale",
                                "expected_build": expected_build,
                                "message": "请刷新页面加载最新版参谋后再继续对话。",
                            },
                        }
                    )

                def _safe_pure_fallback(
                    reason: str, trace: Any = (), executed: Any = ()
                ) -> AdvisorChatResponse:
                    try:
                        request_context.check()
                        return request_context.run(
                            lambda: _advisor_harness._build_same_mode_safe_harness_response(
                                pure_skeleton,
                                reason,
                                trace,
                                executed,
                                harness_scope,
                                eff_viewer.role,
                            )
                        )
                    except _advisor_harness._HarnessDeadline:
                        return _advisor_harness._build_static_timeout_harness_response(
                            pure_skeleton
                        )

                run_kwargs: dict[str, Any] = {
                    "viewer": eff_viewer,
                    "authenticated_role": viewer.role,
                    "lens_switched": lens_switched,
                    "cfg": adv_cfg,
                    "harness_cfg": harness_cfg,
                    "local_draft": pure_skeleton,
                    "message": body.message,
                    "chat_history": body.chat_history,
                    "config_dir": config_dir,
                    "toolset": _advisor_harness.build_harness_toolset(
                        lambda: eff_viewer,
                        config_dir=config_dir,
                        engine=app_engine(),
                        web_base_url=str(request.base_url).rstrip("/"),
                        request_context=request_context,
                    ),
                    "scope_defaults": harness_scope,
                    "request_context": request_context,
                    "_preflight_token": preflight_token,
                    "_preflight_request_id": preflight_req_id,
                }
                try:
                    if event_sink is None:
                        result = _advisor_harness.run_advisor_harness(**run_kwargs)
                    else:
                        streamed: AdvisorChatResponse | None = None
                        for harness_ev in _advisor_harness.iter_advisor_harness_events(
                            **run_kwargs
                        ):
                            if harness_ev.get("type") == "final":
                                payload = harness_ev.get("response")
                                if isinstance(payload, dict):
                                    streamed = AdvisorChatResponse.model_validate(payload)
                            else:
                                with contextlib.suppress(Exception):
                                    event_sink(harness_ev)
                        if streamed is None:
                            raise RuntimeError("harness_stream_without_final")
                        result = streamed
                except _advisor_harness._HarnessCancelled:
                    raise
                except Exception as exc:
                    logger.warning(
                        "Pure Harness 执行异常，返回同模式安全回复：%s", type(exc).__name__
                    )
                    reason = (
                        str(exc)
                        if "零外传" in str(exc) or "ZERO_EGRESS" in str(exc).upper()
                        else "调用自配大模型失败"
                    )
                    result = _safe_pure_fallback(reason)
                if not result.reply.strip():
                    result = _safe_pure_fallback(
                        result.disclosure or "智能工具查账未生效",
                        result.tool_trace,
                    )
                response.headers["Cache-Control"] = "no-store"
                return result.model_copy(update={"route_decision": "local_free"})

        try:
            pure_result = _try_pure_harness_turn()
        except _advisor_harness._HarnessCancelled:
            raise
        except _advisor_harness._HarnessDeadline:
            timeout_draft = AdvisorChatResponse(
                intent="harness_chat",
                intent_label="啄客AI 参谋",
                engine_mode="byok_harness",
                role=eff_viewer.role,
                role_label=_ROLE_LABELS.get(eff_viewer.role, ""),
                reply="",
                disclosure="",
                route_decision="local_free",
            )
            response.headers["Cache-Control"] = "no-store"
            return _advisor_harness._build_static_timeout_harness_response(timeout_draft)
        except AdvisorRateLimitError as exc:
            raise HTTPException(
                429,
                str(exc),
                headers={"Retry-After": str(exc.retry_after_seconds)},
            ) from None
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except OperationalError as exc:
            msg = str(exc).lower()
            if "statement timeout" in msg or "canceling statement" in msg or "querycanceled" in msg:
                if request_context.remaining() <= 0:
                    timeout_draft = AdvisorChatResponse(
                        intent="harness_chat",
                        intent_label="啄客AI 参谋",
                        engine_mode="byok_harness",
                        role=eff_viewer.role,
                        role_label=_ROLE_LABELS.get(eff_viewer.role, ""),
                        reply="",
                        disclosure="",
                        route_decision="local_free",
                    )
                    response.headers["Cache-Control"] = "no-store"
                    return _advisor_harness._build_static_timeout_harness_response(timeout_draft)
                raise HTTPException(504, "参谋查询超时，请缩小时间区间后重试") from None
            raise
        if pure_result is not None:
            return pure_result
        req_now_ts = time.time()
        pre_turn_age_sec = _advisor_router.compute_turn_age_seconds(
            body.prev_turn_ts, now_ts=req_now_ts
        )
        pre_turn = _advisor_router.preprocess_advisor_turn(
            body.message,
            prev_intent=body.prev_intent,
            prev_turn_age_seconds=pre_turn_age_sec,
            explicit_intent=body.intent,
        )
        channel = body.advisor_channel
        utt_directives = _advisor_router.evaluate_utterance_channel_directives(body.message)
        has_fresh_prev_scope = bool(
            body.prev_scope is not None
            and pre_turn_age_sec is not None
            and 0.0 <= float(pre_turn_age_sec) <= 600.0
        )
        topic_reset, unlock_remote, unlock_paid = (
            _advisor_router.parse_explicit_restriction_unlocks(body.message)
        )
        prev_has_restriction = bool(
            body.prev_scope is not None
            and (
                body.prev_scope.forbid_remote
                or body.prev_scope.forbid_paid
                or body.prev_scope.forbid_polish
            )
        )
        inherit_prev_restrictions = bool(
            has_fresh_prev_scope
            and not topic_reset
            and (
                prev_has_restriction
                or pre_turn.inherited_context
                or _advisor_router.is_continuation_utterance(body.message)
                or body.forbid_remote
                or body.forbid_paid
                or body.forbid_polish
            )
        )
        inh_scope = body.prev_scope if inherit_prev_restrictions else None
        inh_remote = bool(inh_scope is not None and inh_scope.forbid_remote and not unlock_remote)
        inh_paid = bool(inh_scope is not None and inh_scope.forbid_paid and not unlock_paid)
        inh_polish = bool(
            inh_scope is not None
            and inh_scope.forbid_polish
            and not (unlock_remote and unlock_paid)
        )
        sticky_forbid_remote = bool(
            body.forbid_remote or utt_directives.forbid_remote or inh_remote
        )
        sticky_forbid_paid = bool(body.forbid_paid or utt_directives.forbid_paid or inh_paid)
        sticky_forbid_polish = bool(
            sticky_forbid_remote
            or sticky_forbid_paid
            or body.forbid_polish
            or utt_directives.forbid_polish
            or utt_directives.forbid_analysis
            or (
                inh_polish
                and (
                    sticky_forbid_remote or sticky_forbid_paid or not (unlock_remote or unlock_paid)
                )
            )
        )
        turn_forbid_remote = bool(channel == "local" or sticky_forbid_remote)
        turn_forbid_paid = bool(turn_forbid_remote or sticky_forbid_paid)
        turn_forbid_polish = bool(
            turn_forbid_remote or turn_forbid_paid or channel == "local" or sticky_forbid_polish
        )
        # 页面版本统一门禁：进入任何外部分发（云端 / 自配模型 / Harness）与系统润色前只判定一次。
        # 页面明确上报了过期版本号时四者全部零调用；未上报版本号的非浏览器客户端沿用既有润色行为
        raw_client_build = str(request.headers.get(COCKPIT_BUILD_HEADER) or "").strip()
        client_build_current = is_cockpit_build_current(raw_client_build or None)
        reported_stale_build = bool(raw_client_build) and not client_build_current
        # 通道授权隔离：仅 auto 且非切视角/演示/只读/业务员/禁外发的 session 身份允许系统润色；
        # 显式 local/byok/cloud_standard/cloud_expert 或切视角预演绝不暗换系统 Gateway。
        # Basic / 企微 / API Token 等非 session 身份与 Cloud / BYOK / Harness 边界对齐，一律不润色
        polish_wanted = (
            body.allow_llm_polish
            and channel == "auto"
            and not turn_forbid_polish
            and not eff_viewer.is_demo
            and not eff_viewer.read_only_token
            and eff_viewer.auth_method == "session"
            and eff_viewer.role != "sales"
            and not lens_switched
        )
        eff_allow_polish = polish_wanted and not reported_stale_build
        harness_pre_cfg = _advisor_harness.load_harness_settings(eff_viewer.tenant_id, config_dir)
        eff_explicit_intent = (
            "help"
            if pre_turn.is_chitchat_or_empty
            else (
                body.intent
                if body.intent
                else (
                    pre_turn.effective_intent if pre_turn.effective_intent != "overview" else None
                )
            )
        )
        slot_scope = (
            contextlib.nullcontext()
            if slot_preheld
            else advisor_request_slot(eff_viewer.tenant_id, eff_viewer.user_id, client_ip)
        )
        # WO-60 二轮：Harness 轻量候选判定必须在 _advisor_question_scope 之前完成——
        # 老板显式启用并签署明文外发知情同意后，脆弱正则的「请确认查询条件」
        # 不得把口语提问挡在 Harness 之外
        harness_pre_candidate = (
            allow_harness
            and harness_pre_cfg.enabled
            and harness_pre_cfg.plaintext_consent
            and body.trigger_source != "user_confirmed"
            and channel in {"auto", "byok"}
            and bool(str(body.message or "").strip())
            and not turn_forbid_remote
            and not turn_forbid_paid
            and not turn_forbid_polish
            and not eff_viewer.is_demo
            and not eff_viewer.read_only_token
            and eff_viewer.auth_method == "session"
            and not lens_switched
            and eff_viewer.role != "sales"
        )
        harness_clarification_draft: AdvisorChatResponse | None = None
        harness_scope: dict[str, str] = {}
        try:
            with slot_scope:
                try:
                    legacy_timeout_ms = _compute_positive_statement_timeout_ms(
                        request_context, ADVISOR_STATEMENT_TIMEOUT_MS
                    )
                except _RequestDeadline:
                    raise HTTPException(504, "参谋查询超时，请缩小时间区间后重试") from None
                with rls_session(
                    eff_viewer.tenant_id,
                    eff_viewer.user_id,
                    rls_role,
                    engine=app_engine(),
                    read_only=True,
                    statement_timeout_ms=legacy_timeout_ms,
                ) as session:
                    top_resolved = _resolve_from_query(session, eff_viewer, f)
                    top_orig_filters = {
                        "period_start": top_resolved.period_start,
                        "period_end": top_resolved.period_end,
                        "as_of_date": top_resolved.as_of_date,
                    }
                    # ZK-SALES-Q：业务员提问涉及财务/成本/应收/货值等敏感域时，鉴权必须绝对
                    # 前置于实体/商品名澄清，防止把“进价/应收”等词送进商品名消歧或泄露候选词。
                    if eff_viewer.role == "sales" and re.search(
                        r"(?:毛利|毛利率|净利|利润|进价|进货价|成本价|采购成本|成本覆盖|"
                        r"经营费用|费用率|厂家返利|厂投|应收账款|应收余额|应收账龄|"
                        r"客户欠款|信用余额|信用额度|逾期明细|应付|资金占用|库存货值|"
                        r"账面货值|采购金额)",
                        str(body.message or ""),
                    ):
                        response.headers["Cache-Control"] = "no-store"
                        return AdvisorChatResponse(
                            intent=pre_turn.effective_intent,
                            intent_label="岗位权限限制",
                            role=eff_viewer.role,
                            role_label=_ROLE_LABELS.get(eff_viewer.role, ""),
                            reply=(
                                f"当前岗位（{_ROLE_LABELS.get(eff_viewer.role, '业务员')}）无权查看"
                                "进价、成本、毛利、费用、应收账龄或库存货值等财务敏感指标；"
                                "如需核对请联系老板或财务账号查看。"
                            ),
                            engine_mode="permission_denied",
                            route_decision="local_free",
                        )
                    resolved, previous_store, clarification = _advisor_question_scope(
                        session, eff_viewer, top_resolved, body, pre_turn
                    )

                    def _harness_scope_defaults(period_src: CockpitFilters) -> dict[str, str]:
                        """Harness 只沿用区间/截止日与前端明确筛选的维度。

                        绝不把问句里误猜的实体名塞进工具全局筛选。
                        """
                        merged = {
                            "period_start": period_src.period_start,
                            "period_end": period_src.period_end,
                            "as_of_date": period_src.as_of_date,
                            "sku": top_resolved.sku,
                            "category": top_resolved.category,
                            "warehouse": top_resolved.warehouse,
                            "dim_key": top_resolved.dim_key,
                            "dim_node": top_resolved.dim_node,
                        }
                        return {key: val for key, val in merged.items() if val}

                    if clarification:
                        response.headers["Cache-Control"] = "no-store"
                        if not harness_pre_candidate:
                            return AdvisorChatResponse(
                                intent=pre_turn.effective_intent,
                                intent_label="请确认查询条件",
                                role=eff_viewer.role,
                                role_label=_ROLE_LABELS.get(eff_viewer.role, ""),
                                reply=clarification,
                                engine_mode="deterministic",
                                route_decision="local_free",
                            )
                        # Harness 候选轮次：澄清文案只作兜底草稿，请求继续进入外部分发段；
                        # Harness 未通过门禁或异常时原样回落它（Harness 未启用时上面已按原逻辑早退）
                        harness_scope = _harness_scope_defaults(resolved)
                        harness_clarification_draft = AdvisorChatResponse(
                            intent=pre_turn.effective_intent,
                            intent_label="请确认查询条件",
                            role=eff_viewer.role,
                            role_label=_ROLE_LABELS.get(eff_viewer.role, ""),
                            reply=clarification,
                            engine_mode="deterministic",
                            route_decision="local_free",
                        )
                        # 跳过了 build_advisor_draft，仍必须带上完整权威公司禁令集，
                        # Harness 出口的公司规则复核才不缺位
                        try:
                            hydrated_rules = hydrate_advisor_knowledge(
                                session,
                                tenant_id=eff_viewer.tenant_id,
                                role=eff_viewer.role,
                                intent=pre_turn.effective_intent or "overview",
                                as_of_date=date.fromisoformat(top_resolved.as_of_date),
                                engine_mode="deterministic",
                            )
                            object.__setattr__(
                                harness_clarification_draft,
                                "_authoritative_company_rules",
                                tuple(hydrated_rules.authoritative_company_rules),
                            )
                        except Exception as exc:
                            logger.warning(
                                "Harness 澄清兜底草稿加载公司规则失败，按空规则集继续：%s",
                                type(exc).__name__,
                            )
                        draft = harness_clarification_draft
                        polish_ctx: AdvisorPolishContext | None = None
                        resolved = top_resolved
                        previous_store = None
                        eff_allow_polish = False
                    elif harness_pre_candidate and pre_turn.is_chitchat_or_empty:
                        # WO-61：打招呼/寒暄直接走 DeepSeek Harness 自然对话，告别旧版使用指南老卡
                        harness_scope = _harness_scope_defaults(top_resolved)
                        harness_clarification_draft = AdvisorChatResponse(
                            intent="chitchat",
                            intent_label="AI 参谋",
                            role=eff_viewer.role,
                            role_label=_ROLE_LABELS.get(eff_viewer.role, ""),
                            reply=(
                                "你好！我是啄客AI 参谋，"
                                "你可以直接问我销售、退货、毛利、库存或渠道经营诊断问题。"
                            ),
                            engine_mode="deterministic",
                            route_decision="local_free",
                        )
                        try:
                            hydrated_rules = hydrate_advisor_knowledge(
                                session,
                                tenant_id=eff_viewer.tenant_id,
                                role=eff_viewer.role,
                                intent="overview",
                                as_of_date=date.fromisoformat(top_resolved.as_of_date),
                                engine_mode="deterministic",
                            )
                            object.__setattr__(
                                harness_clarification_draft,
                                "_authoritative_company_rules",
                                tuple(hydrated_rules.authoritative_company_rules),
                            )
                        except Exception as exc:
                            logger.warning(
                                "Harness 寒暄兜底草稿加载公司规则失败，按空规则集继续：%s",
                                type(exc).__name__,
                            )
                        draft = harness_clarification_draft
                        polish_ctx = None
                        resolved = top_resolved
                        previous_store = None
                        eff_allow_polish = False
                    else:
                        harness_scope = _harness_scope_defaults(resolved)
                        draft, polish_ctx = build_advisor_draft(
                            session,
                            eff_viewer,
                            resolved,
                            message=body.message,
                            explicit_intent=eff_explicit_intent,
                            previous_store=previous_store,
                            period_resolved=True,
                            config_dir=config_dir,
                            allow_llm_polish=eff_allow_polish,
                            lens_switched=lens_switched,
                            authenticated_role=viewer.role,
                            credit_limit_cents=body.credit_limit_cents,
                            advisor_channel=channel,
                        )
                        if draft.query_scope is not None and (
                            sticky_forbid_remote or sticky_forbid_paid or sticky_forbid_polish
                        ):
                            draft = draft.model_copy(
                                update={
                                    "query_scope": draft.query_scope.model_copy(
                                        update={
                                            "forbid_remote": sticky_forbid_remote,
                                            "forbid_paid": sticky_forbid_paid,
                                            "forbid_polish": sticky_forbid_polish,
                                        }
                                    )
                                }
                            )
                        if pre_turn.is_chitchat_or_empty:
                            draft = draft.model_copy(update={"route_decision": "local_free"})
                # 二段式零占连接：关闭只读事务后按通道分发至智能路由 / 云端专家 / BYOK / 本地润色
                # Harness 澄清兜底轮次没有本机信号卡：置为有信号，
                # 避免被「无同口径信号」分支改写或分流
                has_signal = harness_clarification_draft is not None or bool(
                    _cloud_advisor.cloud_signal_metrics(draft)
                )
                if not has_signal:
                    notice = (
                        _NO_SIGNAL_NO_EGRESS_NOTICE
                        if (
                            channel in {"cloud_standard", "cloud_expert", "byok"}
                            and not turn_forbid_remote
                            and not turn_forbid_paid
                        )
                        else ""
                    )
                    draft = draft.model_copy(
                        update={
                            "route_decision": "local_free",
                            "disclosure": draft.disclosure + notice,
                        }
                    )
                handled_external = False
                if (
                    not turn_forbid_remote
                    and not turn_forbid_paid
                    and (
                        channel in {"auto", "cloud_standard", "cloud_expert", "byok"}
                        or (body.trigger_source == "user_confirmed" and channel != "local")
                    )
                    and not eff_viewer.is_demo
                    and not eff_viewer.read_only_token
                    and eff_viewer.auth_method == "session"
                    and not lens_switched
                    and eff_viewer.role != "sales"
                    and draft.engine_mode != "permission_denied"
                ):
                    with http_readonly_rls_session(
                        eff_viewer.tenant_id, eff_viewer.user_id, rls_role, engine=app_engine()
                    ) as cfg_sess:
                        adv_cfg = _cloud_advisor.load_cloud_advisor_config(
                            cfg_sess, eff_viewer.tenant_id
                        )
                        cached_wallet_init = _cloud_advisor.get_cached_wallet_metadata(
                            eff_viewer.tenant_id
                        )
                        policy_init = _cloud_advisor.resolve_live_billing_policy(
                            cached_wallet_init, adv_cfg
                        )
                        daily_used = _cloud_advisor.get_user_daily_credits_used(
                            cfg_sess,
                            eff_viewer.tenant_id,
                            eff_viewer.user_id,
                            std_tariff=int(policy_init["standard"]),
                            exp_tariff=int(policy_init["expert"]),
                        )
                        data_import_epoch = _cloud_advisor.get_data_import_epoch(
                            cfg_sess, eff_viewer.tenant_id
                        )

                    want_byok = body.trigger_source != "user_confirmed" and (
                        channel == "byok"
                        or (
                            channel == "auto" and not adv_cfg.cloud_enabled and adv_cfg.byok_enabled
                        )
                    )
                    want_cloud = (
                        body.trigger_source == "user_confirmed"
                        or channel in {"cloud_standard", "cloud_expert"}
                        or (channel == "auto" and adv_cfg.cloud_enabled)
                    )

                    # WO-60 智能工具查账（Harness）：默认关闭；
                    # 仅老板显式启用且勾选明文外发知情同意时才参与分流
                    harness_cfg = harness_pre_cfg
                    harness_base_ok = (
                        allow_harness
                        and adv_cfg.byok_enabled
                        and harness_cfg.enabled
                        and harness_cfg.plaintext_consent
                        and body.trigger_source != "user_confirmed"
                        and channel in {"auto", "byok"}
                        and bool(str(body.message or "").strip())
                        and not turn_forbid_remote
                        and not turn_forbid_paid
                        and not turn_forbid_polish
                    )
                    if harness_base_ok:
                        harness_base_ok, _harness_code = (
                            _advisor_harness.evaluate_harness_preflight(
                                viewer=eff_viewer,
                                authenticated_role=viewer.role,
                                lens_switched=lens_switched,
                                cfg=adv_cfg,
                                harness_cfg=harness_cfg,
                                config_dir=config_dir,
                            )
                        )
                    # 默认 auto 与显式 byok 通道一律由 Harness 优先接管（即使开通了云端专家）；
                    # 数据完整性盘点类提问同样交给 Harness 调 get_data_completeness_audit 回答。
                    # 点「专家会诊确认条」或显式选云端/local 通道仍走用户指定的通道
                    want_harness = harness_base_ok

                    def _run_harness_turn() -> AdvisorChatResponse:
                        """跑一轮 Harness：返回 byok_harness 结果或已优雅降级的本机草稿。"""
                        base_draft = draft
                        if not has_signal and base_draft.disclosure.endswith(
                            _NO_SIGNAL_NO_EGRESS_NOTICE
                        ):
                            base_draft = base_draft.model_copy(
                                update={
                                    "disclosure": base_draft.disclosure[
                                        : -len(_NO_SIGNAL_NO_EGRESS_NOTICE)
                                    ].strip(" ·")
                                }
                            )
                        run_kwargs: dict[str, Any] = {
                            "viewer": eff_viewer,
                            "authenticated_role": viewer.role,
                            "lens_switched": lens_switched,
                            "cfg": adv_cfg,
                            "harness_cfg": harness_cfg,
                            "local_draft": base_draft,
                            "message": body.message,
                            "chat_history": body.chat_history,
                            "config_dir": config_dir,
                            "toolset": _advisor_harness.build_harness_toolset(
                                lambda: eff_viewer,
                                config_dir=config_dir,
                                engine=app_engine(),
                                web_base_url=str(request.base_url).rstrip("/"),
                            ),
                            "scope_defaults": dict(harness_scope),
                        }
                        if event_sink is None:
                            return _advisor_harness.run_advisor_harness(**run_kwargs)
                        streamed: AdvisorChatResponse | None = None
                        for harness_ev in _advisor_harness.iter_advisor_harness_events(
                            **run_kwargs
                        ):
                            if harness_ev.get("type") == "final":
                                payload = harness_ev.get("response")
                                if isinstance(payload, dict):
                                    streamed = AdvisorChatResponse.model_validate(payload)
                            elif event_sink is not None:
                                with contextlib.suppress(Exception):
                                    event_sink(harness_ev)
                        if streamed is None:
                            raise RuntimeError("harness_stream_without_final")
                        return streamed

                    def _run_harness_or_local() -> AdvisorChatResponse:
                        """Harness 生效则用其结果；未生效或异常一律回落本机草稿，绝不 500。"""
                        try:
                            return _run_harness_turn().model_copy(
                                update={"route_decision": "local_free"}
                            )
                        except Exception as exc:
                            logger.warning(
                                "智能工具查账异常，已回退原有本机链路：%s", type(exc).__name__
                            )
                            return draft.model_copy(update={"route_decision": "local_free"})

                    # 页面版本统一门禁：云端 / 自配模型 / Harness / 系统 Gateway 润色共用一次判定，
                    # 过期时四者全部零调用并统一返回 client_assets_stale + 过期响应头
                    # （保持 200 降级契约，不改状态码）
                    external_want = want_cloud or want_byok or want_harness
                    stale_external = external_want and not client_build_current
                    stale_polish = (
                        not external_want
                        and polish_wanted
                        and reported_stale_build
                        and harness_clarification_draft is None
                        and has_signal
                        and not pre_turn.is_chitchat_or_empty
                    )
                    if stale_external or stale_polish:
                        expected_build = get_cockpit_build_hash()
                        response.headers[COCKPIT_ASSETS_STALE_HEADER] = "1"
                        response.headers[COCKPIT_BUILD_EXPECTED_HEADER] = expected_build
                        stale_msg = (
                            "检测到浏览器缓存了旧版页面，已自动切回本机直查，"
                            "请刷新页面后继续使用外部模型与云端专家服务。"
                        )
                        result = draft.model_copy(
                            update={
                                "route_decision": "local_free",
                                "cloud_cta": {
                                    "kind": "client_assets_stale",
                                    "expected_build": expected_build,
                                    "message": stale_msg,
                                },
                                "disclosure": (
                                    draft.disclosure
                                    + " · 检测到旧版缓存页面，已切回本机直查，请刷新页面"
                                ).strip(" ·"),
                            }
                        )
                        handled_external = True
                    elif harness_clarification_draft is not None and not want_harness:
                        # Harness 候选的澄清轮次未通过门禁：原样回落「请确认查询条件」，
                        # 绝不外发、绝不被云端分流劫持
                        result = draft.model_copy(update={"route_decision": "local_free"})
                        handled_external = True
                    elif want_harness:
                        result = _run_harness_or_local()
                        if (
                            harness_clarification_draft is not None
                            and result.engine_mode == "byok_harness"
                            and result.intent_label == "请确认查询条件"
                        ):
                            # Harness 已接管作答：卡片标题不能再停留在兜底用的「请确认查询条件」
                            result = result.model_copy(update={"intent_label": "智能工具查账"})
                        handled_external = True
                    elif want_cloud:
                        if pre_turn.is_chitchat_or_empty:
                            result = draft.model_copy(update={"route_decision": "local_free"})
                            handled_external = True
                        elif not has_signal:
                            result = draft
                            _, code, msg = _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                viewer=eff_viewer,
                                authenticated_role=viewer.role,
                                lens_switched=lens_switched,
                                cfg=adv_cfg,
                                mode="standard",
                                daily_used=daily_used,
                                intent=draft.intent,
                                config_dir=config_dir,
                            )
                            if code == "local_only_intent_blocked":
                                result = draft.model_copy(
                                    update={
                                        "cloud_cta": {"kind": code, "message": msg},
                                        "disclosure": draft.disclosure + " · " + msg,
                                    }
                                )
                            handled_external = True
                        else:
                            cached_wallet = _cloud_advisor.get_cached_wallet_metadata(
                                eff_viewer.tenant_id
                            )
                            policy = _cloud_advisor.resolve_live_billing_policy(
                                cached_wallet, adv_cfg
                            )
                            std_price = int(policy["standard"])
                            exp_price = int(policy["expert"])
                            eco_price = int(policy["economy"])
                            daily_auto_std_cap = int(policy["per_user_daily_auto_standard_cap"])
                            cfg_version = int(policy["config_version"])
                            content_epoch = str(policy["cloud_content_epoch"])
                            caps = dict(policy["capabilities"])
                            proto_ver = "2" if caps.get("protocol_v2") else "1"

                            filters_sig = (
                                f"{resolved.dim_key or ''}|{resolved.dim_node or ''}|"
                                f"{resolved.dimension_as_of}|{resolved.warehouse or ''}|"
                                f"{resolved.sku or ''}|{resolved.category or ''}|"
                                f"{resolved.store_key or ''}"
                            )
                            data_scope_hash = hashlib.sha256(
                                (
                                    f"{eff_viewer.role}|{viewer.role}|{int(lens_switched)}|"
                                    f"{resolved.period_start}|{resolved.period_end}|"
                                    f"{resolved.as_of_date}|{filters_sig}"
                                ).encode()
                            ).hexdigest()[:32]
                            eff_followup_focus = _cloud_advisor.infer_followup_focus(
                                body.message, body.followup_focus
                            )
                            question_focus = _cloud_advisor.compute_question_focus_signature(
                                body.message, draft.intent, eff_followup_focus
                            )
                            signal_hash = _cloud_advisor.compute_canonical_signal_hash(
                                local_draft=draft,
                                period_start=str(resolved.period_start or ""),
                                period_end=str(resolved.period_end or ""),
                                as_of_date=str(resolved.as_of_date or ""),
                                filters_sig=filters_sig,
                                prev_intent=str(body.prev_intent or ""),
                                followup_focus=eff_followup_focus,
                                question_focus=question_focus,
                            )
                            prev_turn_age_sec = pre_turn_age_sec

                            def _tier_affordable(price: int) -> bool:
                                cap_tot = int(adv_cfg.per_user_daily_credit_cap or 0)
                                return cap_tot <= 0 or (daily_used + int(price)) <= cap_tot

                            def _make_confirm_cta(
                                *,
                                kind: str = "confirm_cloud_diagnosis",
                                reason: str = "",
                                message_text: str = "",
                                cv: int = cfg_version,
                                p_std: int = std_price,
                                p_exp: int = exp_price,
                                p_eco: int = eco_price,
                                include_expert: bool = True,
                            ) -> dict[str, Any]:
                                allow_std = _tier_affordable(p_std)
                                allow_exp = bool(include_expert and _tier_affordable(p_exp))
                                c_msg_id = f"msg_{secrets.token_hex(12)}"
                                std_tok = (
                                    _cloud_advisor.issue_confirm_token(
                                        tenant_id=eff_viewer.tenant_id,
                                        user_id=eff_viewer.user_id,
                                        principal_id=adv_cfg.principal_id,
                                        message_id=c_msg_id,
                                        signal_hash=signal_hash,
                                        config_version=cv,
                                        chosen_tier="standard",
                                        config_dir=config_dir,
                                    )
                                    if allow_std
                                    else ""
                                )
                                exp_tok = (
                                    _cloud_advisor.issue_confirm_token(
                                        tenant_id=eff_viewer.tenant_id,
                                        user_id=eff_viewer.user_id,
                                        principal_id=adv_cfg.principal_id,
                                        message_id=c_msg_id,
                                        signal_hash=signal_hash,
                                        config_version=cv,
                                        chosen_tier="expert",
                                        config_dir=config_dir,
                                    )
                                    if allow_exp
                                    else ""
                                )
                                default_msg = "检测到复杂经营归因，是否请新经销专家团深度会诊？"
                                return {
                                    "kind": kind,
                                    "reason": reason,
                                    "message": message_text or default_msg,
                                    "confirm_message_id": c_msg_id,
                                    "expected_config_version": cv,
                                    "tariffs": {
                                        "standard": p_std,
                                        "expert": p_exp,
                                        "economy": p_eco,
                                    },
                                    "expert_confirm_token": exp_tok,
                                    "standard_confirm_token": std_tok,
                                    "original_message": body.message,
                                    "original_intent": draft.intent or body.intent or "",
                                    "original_prev_intent": body.prev_intent or "",
                                    "original_prev_turn_ts": body.prev_turn_ts,
                                    "original_followup_focus": eff_followup_focus,
                                }

                            def _handle_cloud_err(
                                c_exc: _cloud_advisor.CloudAdvisorError,
                                *,
                                silent_auto_standard: bool,
                                refund_auto_std: int = 0,
                                refund_admin_exp: int = 0,
                            ) -> AdvisorChatResponse:
                                if c_exc.code == "cloud_submit_timeout_unknown":
                                    # 提交请求已发出但响应超时或连接中断、受理与扣费状态未知：
                                    # 严禁自动重提、提前释放自动封顶占用或伪称已退款/未收费
                                    ex_meta = c_exc.extra if isinstance(c_exc.extra, dict) else {}
                                    amb_req = str(ex_meta.get("req_id") or "").strip()
                                    req_note = f"请求号 {amb_req}，" if amb_req else ""
                                    return draft.model_copy(
                                        update={
                                            "route_decision": "local_free",
                                            "disclosure": (
                                                draft.disclosure + " · 云端提交连接中断或响应超时，"
                                                "受理与费用状态待核"
                                                f"（{req_note}未重复提交，费用以账户明细为准），"
                                                "已先直出本机账本数字"
                                            ).strip(" ·"),
                                        }
                                    )
                                if refund_auto_std > 0 or refund_admin_exp > 0:
                                    with (
                                        contextlib.suppress(Exception),
                                        rls_session(
                                            eff_viewer.tenant_id,
                                            eff_viewer.user_id,
                                            rls_role,
                                            engine=app_engine(),
                                        ) as ref_sess,
                                    ):
                                        if refund_auto_std > 0:
                                            _cloud_advisor.refund_local_auto_standard_cap(
                                                ref_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                user_id=eff_viewer.user_id,
                                                credits_delta=refund_auto_std,
                                            )
                                        if refund_admin_exp > 0:
                                            _cloud_advisor.refund_local_admin_auto_expert_cap(
                                                ref_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                user_id=eff_viewer.user_id,
                                                credits_delta=refund_admin_exp,
                                            )
                                if c_exc.code == "cloud_submit_duplicate_inflight":
                                    ex_dup = c_exc.extra if isinstance(c_exc.extra, dict) else {}
                                    dup_req = str(ex_dup.get("req_id") or "").strip()
                                    dup_note = f"（请求号 {dup_req}）" if dup_req else ""
                                    return draft.model_copy(
                                        update={
                                            "route_decision": "local_free",
                                            "disclosure": (
                                                draft.disclosure
                                                + f" · 上一笔同范围云端请求{dup_note}"
                                                "受理与费用状态待核，为防重复扣费暂未重复提交，"
                                                "已先直出本机账本数字"
                                            ).strip(" ·"),
                                        }
                                    )
                                if c_exc.code == "tariff_changed":
                                    ex = c_exc.extra if isinstance(c_exc.extra, dict) else {}
                                    ex_cv = ex.get("config_version") or ex.get(
                                        "current_config_version"
                                    )
                                    ex_tariff = ex.get("tariff")
                                    fresh_wallet: dict[str, Any] | None = None
                                    if (
                                        isinstance(ex_cv, int)
                                        and not isinstance(ex_cv, bool)
                                        and ex_cv >= 1
                                        and isinstance(ex_tariff, dict)
                                        and ex_tariff
                                    ):
                                        fresh_wallet = {
                                            "config_version": int(ex_cv),
                                            "tariff": ex_tariff,
                                            "policy": ex.get("policy") or {},
                                            "cloud_content_epoch": ex.get("cloud_content_epoch")
                                            or content_epoch,
                                            "capabilities": caps,
                                        }
                                    else:
                                        fresh_wallet = _cloud_advisor.fetch_cloud_wallet(
                                            adv_cfg, config_dir=config_dir
                                        )
                                    if fresh_wallet is None:
                                        return draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "disclosure": (
                                                    draft.disclosure
                                                    + " · 云端服务配置已更新，"
                                                    + "请刷新对话面板后重试"
                                                ).strip(" ·"),
                                            }
                                        )
                                    _cloud_advisor.cache_wallet_metadata_in_memory(
                                        eff_viewer.tenant_id, fresh_wallet
                                    )
                                    new_pol = _cloud_advisor.resolve_live_billing_policy(
                                        fresh_wallet, adv_cfg
                                    )
                                    new_cv = int(new_pol["config_version"])
                                    if viewer.role in {"boss", "admin"}:
                                        with (
                                            contextlib.suppress(Exception),
                                            rls_session(
                                                eff_viewer.tenant_id,
                                                eff_viewer.user_id,
                                                rls_role,
                                                engine=app_engine(),
                                            ) as sync_sess,
                                        ):
                                            _cloud_advisor.sync_cloud_wallet_metadata(
                                                sync_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                wallet=fresh_wallet,
                                            )
                                    n_std = int(new_pol["standard"])
                                    n_exp = int(new_pol["expert"])
                                    n_eco = int(new_pol["economy"])
                                    return draft.model_copy(
                                        update={
                                            "route_decision": "confirm_expert",
                                            "cloud_cta": _make_confirm_cta(
                                                kind="tariff_changed",
                                                reason="tariff_changed",
                                                message_text=(
                                                    "云端服务配置已更新，请重新确认专家档位后继续："
                                                ),
                                                cv=new_cv,
                                                p_std=n_std,
                                                p_exp=n_exp,
                                                p_eco=n_eco,
                                                include_expert=True,
                                            ),
                                            "disclosure": (
                                                draft.disclosure
                                                + " · 云端配置已更新，请重新确认后继续"
                                            ).strip(" ·"),
                                        }
                                    )
                                if c_exc.code == "team_expert_busy":
                                    if silent_auto_standard:
                                        return draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "disclosure": (
                                                    draft.disclosure
                                                    + " · 云端通道繁忙，"
                                                    + "已直出本机账本数字"
                                                ).strip(" ·"),
                                            }
                                        )
                                    return draft.model_copy(
                                        update={
                                            "route_decision": "confirm_expert",
                                            "cloud_cta": _make_confirm_cta(
                                                kind="team_expert_busy",
                                                reason="team_expert_busy",
                                                message_text=(
                                                    "公司当前已有同事在使用专家团会诊，"
                                                    "可改请资深专家分析或先看本机数字："
                                                ),
                                                include_expert=False,
                                            ),
                                            "disclosure": (
                                                draft.disclosure
                                                + " · 公司已有专家团会诊进行中，可改请资深专家"
                                            ).strip(" ·"),
                                        }
                                    )
                                if (
                                    silent_auto_standard
                                    and channel == "auto"
                                    and adv_cfg.byok_enabled
                                    and not turn_forbid_remote
                                    and not turn_forbid_paid
                                    and not turn_forbid_polish
                                ):
                                    with contextlib.suppress(Exception):
                                        byok_fb = _cloud_advisor.run_byok_advisor_reply(
                                            viewer=eff_viewer,
                                            authenticated_role=viewer.role,
                                            lens_switched=lens_switched,
                                            cfg=adv_cfg,
                                            local_draft=draft,
                                            intent=draft.intent,
                                            user_message=body.message,
                                            config_dir=config_dir,
                                        )
                                        if byok_fb.engine_mode == "byok_verified":
                                            upd_fb: dict[str, Any] = {
                                                "route_decision": "local_free",
                                                "disclosure": (
                                                    f"{byok_fb.disclosure}"
                                                    " · 云端通道暂未就绪（实扣 0 积分），"
                                                    "已自动切换自有大模型作答"
                                                ).strip(" ·"),
                                            }
                                            if c_exc.code == "credits_exhausted":
                                                upd_fb["cloud_balance_credits"] = int(
                                                    c_exc.extra.get("balance_credits") or 0
                                                )
                                            return byok_fb.model_copy(update=upd_fb)
                                if c_exc.code == "credits_exhausted":
                                    return draft.model_copy(
                                        update={
                                            "route_decision": "local_free",
                                            "cloud_balance_credits": int(
                                                c_exc.extra.get("balance_credits") or 0
                                            ),
                                            "cloud_cta": (
                                                None
                                                if silent_auto_standard
                                                else {
                                                    "kind": "credits_exhausted",
                                                    "message": c_exc.message,
                                                    "byok_enabled": adv_cfg.byok_enabled,
                                                }
                                            ),
                                            "disclosure": (
                                                draft.disclosure + " · " + c_exc.message
                                            ).strip(" ·"),
                                        }
                                    )
                                return draft.model_copy(
                                    update={
                                        "route_decision": "local_free",
                                        "disclosure": (
                                            draft.disclosure
                                            + f" · 云端暂未就绪（{c_exc.message}），已直出本机"
                                        ).strip(" ·"),
                                    }
                                )

                            def _refund_reserved_caps(
                                *, refund_auto_std: int = 0, refund_admin_exp: int = 0
                            ) -> bool:
                                if refund_auto_std <= 0 and refund_admin_exp <= 0:
                                    return False
                                did_call = False
                                try:
                                    with rls_session(
                                        eff_viewer.tenant_id,
                                        eff_viewer.user_id,
                                        rls_role,
                                        engine=app_engine(),
                                    ) as ref_sess:
                                        if refund_auto_std > 0:
                                            _cloud_advisor.refund_local_auto_standard_cap(
                                                ref_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                user_id=eff_viewer.user_id,
                                                credits_delta=refund_auto_std,
                                            )
                                            did_call = True
                                        if refund_admin_exp > 0:
                                            _cloud_advisor.refund_local_admin_auto_expert_cap(
                                                ref_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                user_id=eff_viewer.user_id,
                                                credits_delta=refund_admin_exp,
                                            )
                                            did_call = True
                                    return did_call
                                except Exception:
                                    return False

                            def _handle_unexpected_cloud_err(
                                exc: Exception,
                                *,
                                refund_auto_std: int = 0,
                                refund_admin_exp: int = 0,
                            ) -> AdvisorChatResponse:
                                logger.warning(
                                    "云端专家参谋调用异常，已回退本机确定性草稿：%s",
                                    type(exc).__name__,
                                    exc_info=True,
                                )
                                refunded = _refund_reserved_caps(
                                    refund_auto_std=refund_auto_std,
                                    refund_admin_exp=refund_admin_exp,
                                )
                                hint = (
                                    "云端调用异常，已退回本机自动额度并直出本机账本数字"
                                    if refunded
                                    else "云端调用异常，已直出本机账本数字"
                                )
                                return draft.model_copy(
                                    update={
                                        "route_decision": "local_free",
                                        "disclosure": (
                                            f"{draft.disclosure} · {hint}（费用以账户明细为准）"
                                        ).strip(" ·"),
                                    }
                                )

                            def _lookup_cache_safe(
                                req_tier: Literal["standard", "expert"],
                            ) -> tuple[AdvisorChatResponse, Literal["standard", "expert"]] | None:
                                try:
                                    with http_readonly_rls_session(
                                        eff_viewer.tenant_id,
                                        eff_viewer.user_id,
                                        rls_role,
                                        engine=app_engine(),
                                    ) as cache_sess:
                                        return _cloud_advisor.lookup_cloud_advisor_cache(
                                            cache_sess,
                                            tenant_id=eff_viewer.tenant_id,
                                            user_id=eff_viewer.user_id,
                                            auth_method=eff_viewer.auth_method,
                                            data_scope_hash=data_scope_hash,
                                            waiver_flag=bool(adv_cfg.cloud_sensitive_signal_waiver),
                                            signal_hash=signal_hash,
                                            requested_tier=req_tier,
                                            cloud_content_epoch=content_epoch,
                                            data_import_epoch=data_import_epoch,
                                            viewer_role=eff_viewer.role,
                                            local_draft=draft,
                                        )
                                except Exception:
                                    return None

                            def _check_ambiguous_submit(
                                req_tier: Literal["standard", "expert"],
                            ) -> str | None:
                                mem_hit = _cloud_advisor.get_pending_ambiguous_cloud_submit(
                                    tenant_id=eff_viewer.tenant_id,
                                    user_id=eff_viewer.user_id,
                                    signal_hash=signal_hash,
                                    mode=req_tier,
                                )
                                if mem_hit:
                                    return mem_hit
                                try:
                                    with http_readonly_rls_session(
                                        eff_viewer.tenant_id,
                                        eff_viewer.user_id,
                                        rls_role,
                                        engine=app_engine(),
                                    ) as amb_sess:
                                        return _cloud_advisor.get_pending_ambiguous_cloud_submit(
                                            tenant_id=eff_viewer.tenant_id,
                                            user_id=eff_viewer.user_id,
                                            signal_hash=signal_hash,
                                            mode=req_tier,
                                            session=amb_sess,
                                        )
                                except Exception:
                                    return None

                            # ------ 分支 A：用户点击确认条发起（全路径凭证硬拦截） ------
                            if body.trigger_source == "user_confirmed":
                                chosen = body.chosen_tier
                                if (
                                    chosen not in ("standard", "expert")
                                    or body.expected_config_version is None
                                ):
                                    result = draft.model_copy(
                                        update={
                                            "route_decision": "local_free",
                                            "disclosure": (
                                                draft.disclosure
                                                + " · 缺少有效专家档位确认参数，已直出本机"
                                            ).strip(" ·"),
                                        }
                                    )
                                    handled_external = True
                                else:
                                    ok_elig, elig_code, elig_msg = (
                                        _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                            viewer=eff_viewer,
                                            authenticated_role=viewer.role,
                                            lens_switched=lens_switched,
                                            cfg=adv_cfg,
                                            mode=chosen,
                                            daily_used=daily_used,
                                            intent=draft.intent,
                                            tariff_standard=std_price,
                                            tariff_expert=exp_price,
                                            config_dir=config_dir,
                                        )
                                    )
                                    if not ok_elig:
                                        result = draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "cloud_cta": {
                                                    "kind": elig_code,
                                                    "message": elig_msg,
                                                },
                                                "disclosure": (
                                                    draft.disclosure + " · " + elig_msg
                                                ).strip(" ·"),
                                            }
                                        )
                                        handled_external = True
                                    else:
                                        # 严格先验凭证再查缓存，确保无合法凭证绝不走任何确认分支
                                        req_id = f"zkreq_{secrets.token_hex(16)}"
                                        if int(body.expected_config_version) != cfg_version:
                                            tok_ok, tok_reason = (
                                                False,
                                                "config_version_mismatch",
                                            )
                                        else:
                                            with rls_session(
                                                eff_viewer.tenant_id,
                                                eff_viewer.user_id,
                                                rls_role,
                                                engine=app_engine(),
                                            ) as tok_sess:
                                                tok_ok, tok_reason = (
                                                    _cloud_advisor.verify_and_consume_confirm_token(
                                                        tok_sess,
                                                        tenant_id=eff_viewer.tenant_id,
                                                        user_id=eff_viewer.user_id,
                                                        principal_id=adv_cfg.principal_id,
                                                        message_id=body.confirm_message_id or "",
                                                        signal_hash=signal_hash,
                                                        config_version=cfg_version,
                                                        chosen_tier=chosen,
                                                        token=body.confirm_token,
                                                        req_id=req_id,
                                                        config_dir=config_dir,
                                                    )
                                                )
                                        if not tok_ok:
                                            if tok_reason == "config_version_mismatch":
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "confirm_expert",
                                                        "cloud_cta": _make_confirm_cta(
                                                            kind="tariff_changed",
                                                            reason="tariff_changed",
                                                            message_text=(
                                                                "云端服务配置已更新，请重新确认专家档位后继续："
                                                            ),
                                                        ),
                                                        "disclosure": (
                                                            draft.disclosure
                                                            + " · 云端配置已更新，请重新确认后继续"
                                                        ).strip(" ·"),
                                                    }
                                                )
                                            else:
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "local_free",
                                                        "disclosure": (
                                                            draft.disclosure
                                                            + " · 确认凭证无效或已使用，"
                                                            + "已直出本机账本数字"
                                                        ).strip(" ·"),
                                                    }
                                                )
                                            handled_external = True
                                        else:
                                            cached_hit = _lookup_cache_safe(chosen)
                                            if cached_hit is not None:
                                                result = cached_hit[0]
                                                handled_external = True
                                            else:
                                                amb_hit = _check_ambiguous_submit(chosen)
                                                if amb_hit:
                                                    amb_txt = (
                                                        " · 上一笔同范围云端请求"
                                                        f"（请求号 {amb_hit}）"
                                                        "受理与费用状态待核，为防重复扣费暂未重复提交，"
                                                        "已先直出本机账本数字"
                                                    )
                                                    result = draft.model_copy(
                                                        update={
                                                            "route_decision": "local_free",
                                                            "disclosure": (
                                                                draft.disclosure + amb_txt
                                                            ).strip(" ·"),
                                                        }
                                                    )
                                                    handled_external = True
                                                else:
                                                    try:
                                                        need_c = (
                                                            exp_price
                                                            if chosen == "expert"
                                                            else std_price
                                                        )
                                                        cap_locked_ok = True
                                                        sub: dict[str, Any] = {}
                                                        with rls_session(
                                                            eff_viewer.tenant_id,
                                                            eff_viewer.user_id,
                                                            rls_role,
                                                            engine=app_engine(),
                                                        ) as job_sess:
                                                            ca_mod = _cloud_advisor
                                                            cap_locked_ok = _lock_cloud_daily_cap(
                                                                job_sess,
                                                                tenant_id=eff_viewer.tenant_id,
                                                                user_id=eff_viewer.user_id,
                                                                need_credits=need_c,
                                                                total_daily_cap=(
                                                                    adv_cfg.per_user_daily_credit_cap
                                                                ),
                                                                std_tariff=std_price,
                                                                exp_tariff=exp_price,
                                                            )
                                                            if cap_locked_ok:
                                                                sub_fn = (
                                                                    ca_mod.submit_cloud_advisor_job
                                                                )
                                                                sub = sub_fn(
                                                                    job_sess,
                                                                    viewer=eff_viewer,
                                                                    cfg=adv_cfg,
                                                                    local_draft=draft,
                                                                    mode=chosen,
                                                                    config_dir=config_dir,
                                                                    req_id=req_id,
                                                                    protocol_version=proto_ver,
                                                                    expected_config_version=cfg_version,
                                                                    trigger_source="user_confirmed",
                                                                    client_js_build=raw_client_build,
                                                                    data_scope_hash=data_scope_hash,
                                                                    signal_hash=signal_hash,
                                                                    cloud_content_epoch=content_epoch,
                                                                    data_import_epoch=data_import_epoch,
                                                                    followup_focus=eff_followup_focus,
                                                                    orig_filters=top_orig_filters,
                                                                )
                                                        if not cap_locked_ok:
                                                            cap_ex_msg = (
                                                                "今日个人云端分析已达每日上限，"
                                                                "已自动切换本机台账直查"
                                                            )
                                                            cap_cta = {
                                                                "kind": "daily_cap_exceeded",
                                                                "message": cap_ex_msg,
                                                            }
                                                            result = draft.model_copy(
                                                                update={
                                                                    "route_decision": "local_free",
                                                                    "cloud_cta": cap_cta,
                                                                    "disclosure": (
                                                                        draft.disclosure
                                                                        + " · "
                                                                        + cap_ex_msg
                                                                    ).strip(" ·"),
                                                                }
                                                            )
                                                        else:
                                                            tier_tag = (
                                                                "专家团会诊"
                                                                if chosen == "expert"
                                                                else "资深专家分析"
                                                            )
                                                            trig_user = "user_confirmed"
                                                            pend_mode = "cloud_expert_pending"
                                                            c_jid = (
                                                                str(sub.get("cloud_job_id") or "")
                                                                or None
                                                            )
                                                            result = draft.model_copy(
                                                                update={
                                                                    "engine_mode": pend_mode,
                                                                    "cloud_job_id": c_jid,
                                                                    "cloud_job_token": sub[
                                                                        "job_token"
                                                                    ],
                                                                    "cloud_poll_after_ms": sub[
                                                                        "poll_after_ms"
                                                                    ],
                                                                    "cloud_actual_tier": chosen,
                                                                    "cloud_trigger_source": (
                                                                        trig_user
                                                                    ),
                                                                    "route_decision": trig_user,
                                                                    "disclosure": (
                                                                        draft.disclosure
                                                                        + f" · 已发起云端{tier_tag}"
                                                                        + "，稍候自动呈现"
                                                                    ).strip(" ·"),
                                                                }
                                                            )
                                                        handled_external = True
                                                    except (
                                                        _cloud_advisor.CloudAdvisorError
                                                    ) as c_exc:
                                                        result = _handle_cloud_err(
                                                            c_exc, silent_auto_standard=False
                                                        )
                                                        handled_external = True
                                                    except HTTPException:
                                                        raise
                                                    except Exception as exc:
                                                        result = _handle_unexpected_cloud_err(exc)
                                                        handled_external = True

                            # ---------- 分支 B：常态对话（确定性 6 步口语智能分流） ----------
                            else:
                                route_res = _advisor_router.route_advisor_message(
                                    body.message,
                                    intent=draft.intent,
                                    prev_intent=body.prev_intent,
                                    prev_turn_age_seconds=prev_turn_age_sec,
                                    cloud_sensitive_signal_waiver=adv_cfg.cloud_sensitive_signal_waiver,
                                    explicit_channel=channel,
                                    forbid_remote=turn_forbid_remote,
                                    forbid_paid=turn_forbid_paid,
                                )
                                # P0-1：若分流器升级或继承了目标意图，重算本机草稿与信号摘要
                                if (
                                    route_res.effective_intent
                                    and route_res.effective_intent != draft.intent
                                ):
                                    with http_readonly_rls_session(
                                        eff_viewer.tenant_id,
                                        eff_viewer.user_id,
                                        rls_role,
                                        engine=app_engine(),
                                    ) as upg_sess:
                                        draft, polish_ctx = build_advisor_draft(
                                            upg_sess,
                                            eff_viewer,
                                            resolved,
                                            message=body.message,
                                            explicit_intent=route_res.effective_intent,
                                            previous_store=previous_store,
                                            period_resolved=True,
                                            config_dir=config_dir,
                                            allow_llm_polish=eff_allow_polish,
                                            lens_switched=lens_switched,
                                            authenticated_role=viewer.role,
                                            credit_limit_cents=body.credit_limit_cents,
                                            advisor_channel=channel,
                                        )
                                    if draft.query_scope is not None and (
                                        turn_forbid_remote or turn_forbid_paid or turn_forbid_polish
                                    ):
                                        draft = draft.model_copy(
                                            update={
                                                "query_scope": draft.query_scope.model_copy(
                                                    update={
                                                        "forbid_remote": turn_forbid_remote,
                                                        "forbid_paid": turn_forbid_paid,
                                                        "forbid_polish": turn_forbid_polish,
                                                    }
                                                )
                                            }
                                        )
                                    has_signal = bool(_cloud_advisor.cloud_signal_metrics(draft))
                                    if not has_signal:
                                        result = draft.model_copy(
                                            update={"route_decision": "local_free"}
                                        )
                                        handled_external = True
                                    q_sig_fn = _cloud_advisor.compute_question_focus_signature
                                    question_focus = q_sig_fn(
                                        body.message, draft.intent, eff_followup_focus
                                    )
                                    signal_hash = _cloud_advisor.compute_canonical_signal_hash(
                                        local_draft=draft,
                                        period_start=str(resolved.period_start or ""),
                                        period_end=str(resolved.period_end or ""),
                                        as_of_date=str(resolved.as_of_date or ""),
                                        filters_sig=filters_sig,
                                        prev_intent=str(body.prev_intent or ""),
                                        followup_focus=eff_followup_focus,
                                        question_focus=question_focus,
                                    )
                                if handled_external:
                                    pass
                                elif route_res.decision == "local_free":
                                    if (
                                        route_res.reason == "local_only_intent_no_waiver"
                                        and channel in {"auto", "cloud_standard", "cloud_expert"}
                                    ):
                                        _, elig_code, elig_msg = (
                                            _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                                viewer=eff_viewer,
                                                authenticated_role=viewer.role,
                                                lens_switched=lens_switched,
                                                cfg=adv_cfg,
                                                mode="standard",
                                                daily_used=daily_used,
                                                intent=draft.intent,
                                                tariff_standard=std_price,
                                                tariff_expert=exp_price,
                                                config_dir=config_dir,
                                            )
                                        )
                                        result = draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "cloud_cta": {
                                                    "kind": elig_code,
                                                    "message": elig_msg,
                                                },
                                                "disclosure": (
                                                    draft.disclosure + " · " + elig_msg
                                                ).strip(" ·"),
                                            }
                                        )
                                    elif (
                                        harness_base_ok
                                        and channel == "auto"
                                        and not (
                                            route_res.forbid_remote
                                            or route_res.forbid_paid
                                            or route_res.forbid_polish
                                            or route_res.force_local_fact
                                        )
                                    ):
                                        result = _run_harness_or_local()
                                    elif (
                                        channel == "auto"
                                        and adv_cfg.byok_enabled
                                        and has_signal
                                        and not pre_turn.is_chitchat_or_empty
                                        and not turn_forbid_remote
                                        and not turn_forbid_paid
                                        and not turn_forbid_polish
                                        and draft.engine_mode != "permission_denied"
                                        and _advisor_router.should_auto_fallback_to_byok(
                                            body.message, route_res
                                        )
                                    ):
                                        byok_res = _cloud_advisor.run_byok_advisor_reply(
                                            viewer=eff_viewer,
                                            authenticated_role=viewer.role,
                                            lens_switched=lens_switched,
                                            cfg=adv_cfg,
                                            local_draft=draft,
                                            intent=draft.intent,
                                            user_message=body.message,
                                            config_dir=config_dir,
                                        )
                                        result = byok_res.model_copy(
                                            update={"route_decision": "local_free"}
                                        )
                                    else:
                                        result = draft.model_copy(
                                            update={"route_decision": "local_free"}
                                        )
                                    handled_external = True
                                else:
                                    # P0 红线：仅 auto_standard 允许自动扣分；
                                    # confirm_expert 在 cloud_standard 下仍须确认条
                                    elig_mode: Literal["standard", "expert"] = (
                                        "standard"
                                        if (
                                            route_res.decision == "auto_standard"
                                            or channel == "cloud_standard"
                                        )
                                        else "expert"
                                    )
                                    ok_elig, elig_code, elig_msg = (
                                        _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                            viewer=eff_viewer,
                                            authenticated_role=viewer.role,
                                            lens_switched=lens_switched,
                                            cfg=adv_cfg,
                                            mode=elig_mode,
                                            daily_used=daily_used,
                                            intent=draft.intent,
                                            tariff_standard=std_price,
                                            tariff_expert=exp_price,
                                            config_dir=config_dir,
                                        )
                                    )
                                    if not ok_elig:
                                        cta = (
                                            {"kind": elig_code, "message": elig_msg}
                                            if channel in {"cloud_standard", "cloud_expert"}
                                            else None
                                        )
                                        result = draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "cloud_cta": cta,
                                                "disclosure": (
                                                    draft.disclosure + " · " + elig_msg
                                                ).strip(" ·")
                                                if cta
                                                else draft.disclosure,
                                            }
                                        )
                                        handled_external = True
                                    else:
                                        # 鉴权通过后先查本地 9 维缓存：命中 0 分秒回且绝不弹确认条
                                        cached_hit = _lookup_cache_safe(elig_mode)
                                        if cached_hit is not None:
                                            result = cached_hit[0]
                                            handled_external = True
                                        elif route_res.decision == "auto_standard":
                                            amb_auto = _check_ambiguous_submit("standard")
                                            if amb_auto:
                                                amb_auto_txt = (
                                                    f" · 上一笔同范围云端请求（请求号 {amb_auto}）"
                                                    "受理与费用状态待核，为防重复扣费暂未重复提交，"
                                                    "已先直出本机账本数字"
                                                )
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "local_free",
                                                        "disclosure": (
                                                            draft.disclosure + amb_auto_txt
                                                        ).strip(" ·"),
                                                    }
                                                )
                                                handled_external = True
                                                cap_ok = False
                                            else:
                                                # Step 5：本地 DB 事务原子校验当日自动标准封顶
                                                with rls_session(
                                                    eff_viewer.tenant_id,
                                                    eff_viewer.user_id,
                                                    rls_role,
                                                    engine=app_engine(),
                                                ) as cap_sess:
                                                    cap_ok, _after_auto = (
                                                        _cloud_advisor.try_reserve_local_auto_standard_cap(
                                                            cap_sess,
                                                            tenant_id=eff_viewer.tenant_id,
                                                            user_id=eff_viewer.user_id,
                                                            credits_delta=std_price,
                                                            daily_auto_cap=daily_auto_std_cap,
                                                            total_daily_cap=adv_cfg.per_user_daily_credit_cap,
                                                            std_tariff=std_price,
                                                            exp_tariff=exp_price,
                                                        )
                                                    )
                                                    if not cap_ok:
                                                        with contextlib.suppress(Exception):
                                                            ca_mod = _cloud_advisor
                                                            used_fn = (
                                                                ca_mod.get_user_daily_credits_used
                                                            )
                                                            daily_used = used_fn(
                                                                cap_sess,
                                                                eff_viewer.tenant_id,
                                                                eff_viewer.user_id,
                                                                std_tariff=std_price,
                                                                exp_tariff=exp_price,
                                                            )
                                            if handled_external:
                                                pass
                                            elif not cap_ok:
                                                if not _tier_affordable(std_price):
                                                    cap_msg = (
                                                        "今日个人云端分析已达每日上限，"
                                                        "已自动切换本机台账直查"
                                                    )
                                                    result = draft.model_copy(
                                                        update={
                                                            "route_decision": "local_free",
                                                            "cloud_cta": (
                                                                {
                                                                    "kind": "daily_cap_exceeded",
                                                                    "message": cap_msg,
                                                                }
                                                                if channel
                                                                in {
                                                                    "cloud_standard",
                                                                    "cloud_expert",
                                                                }
                                                                else None
                                                            ),
                                                            "disclosure": (
                                                                draft.disclosure + " · " + cap_msg
                                                            ).strip(" ·"),
                                                        }
                                                    )
                                                else:
                                                    result = draft.model_copy(
                                                        update={
                                                            "route_decision": "confirm_expert",
                                                            "cloud_cta": _make_confirm_cta(
                                                                kind="confirm_cloud_diagnosis",
                                                                reason="daily_auto_cap_reached",
                                                                message_text=(
                                                                    "今日自动云端分析已达每日上限，"
                                                                    "如需继续请手动选择专家档位："
                                                                ),
                                                            ),
                                                            "disclosure": (
                                                                draft.disclosure
                                                                + " · 今日自动分析上限已满，"
                                                                + "已直出本机账本数字"
                                                            ).strip(" ·"),
                                                        }
                                                    )
                                                handled_external = True
                                            else:
                                                try:
                                                    with rls_session(
                                                        eff_viewer.tenant_id,
                                                        eff_viewer.user_id,
                                                        rls_role,
                                                        engine=app_engine(),
                                                    ) as job_sess:
                                                        sub_fn = (
                                                            _cloud_advisor.submit_cloud_advisor_job
                                                        )
                                                        sub = sub_fn(
                                                            job_sess,
                                                            viewer=eff_viewer,
                                                            cfg=adv_cfg,
                                                            local_draft=draft,
                                                            mode="standard",
                                                            config_dir=config_dir,
                                                            protocol_version=proto_ver,
                                                            expected_config_version=cfg_version,
                                                            trigger_source="auto_standard_rule",
                                                            client_js_build=raw_client_build,
                                                            data_scope_hash=data_scope_hash,
                                                            signal_hash=signal_hash,
                                                            cloud_content_epoch=content_epoch,
                                                            data_import_epoch=data_import_epoch,
                                                            reserved_auto_standard_credits=std_price,
                                                            followup_focus=eff_followup_focus,
                                                            orig_filters=top_orig_filters,
                                                            user_message=body.message,
                                                        )
                                                    trig_auto = "auto_standard_rule"
                                                    result = draft.model_copy(
                                                        update={
                                                            "engine_mode": "cloud_expert_pending",
                                                            "cloud_job_id": str(
                                                                sub.get("cloud_job_id") or ""
                                                            )
                                                            or None,
                                                            "cloud_job_token": sub["job_token"],
                                                            "cloud_poll_after_ms": sub[
                                                                "poll_after_ms"
                                                            ],
                                                            "cloud_actual_tier": "standard",
                                                            "cloud_trigger_source": trig_auto,
                                                            "route_decision": "auto_standard",
                                                            "disclosure": (
                                                                draft.disclosure
                                                                + " · 资深专家研判中，稍候自动呈现"
                                                            ).strip(" ·"),
                                                        }
                                                    )
                                                    handled_external = True
                                                except _cloud_advisor.CloudAdvisorError as c_exc:
                                                    result = _handle_cloud_err(
                                                        c_exc,
                                                        silent_auto_standard=True,
                                                        refund_auto_std=std_price,
                                                    )
                                                    handled_external = True
                                                except HTTPException:
                                                    _refund_reserved_caps(refund_auto_std=std_price)
                                                    raise
                                                except Exception as exc:
                                                    result = _handle_unexpected_cloud_err(
                                                        exc, refund_auto_std=std_price
                                                    )
                                                    handled_external = True
                                        elif channel == "cloud_standard":
                                            amb_std_manual = _check_ambiguous_submit("standard")
                                            if amb_std_manual:
                                                amb_std_txt = (
                                                    " · 上一笔同范围云端请求"
                                                    f"（请求号 {amb_std_manual}）"
                                                    "受理与费用状态待核，为防重复扣费暂未重复提交，"
                                                    "已先直出本机账本数字"
                                                )
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "local_free",
                                                        "disclosure": (
                                                            draft.disclosure + amb_std_txt
                                                        ).strip(" ·"),
                                                    }
                                                )
                                            else:
                                                # 用户显式在“日常”模式下触发复杂问题或短追问：
                                                # 严禁静默扣分，仅签发标准档确认条供用户确认！
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "confirm_expert",
                                                        "cloud_cta": _make_confirm_cta(
                                                            kind="confirm_cloud_diagnosis",
                                                            reason=route_res.reason,
                                                            message_text=(
                                                                "是否请资深专家进行云端分析？"
                                                            ),
                                                            include_expert=False,
                                                        ),
                                                        "disclosure": (
                                                            draft.disclosure
                                                            + " · 已先直出本机账本数字，"
                                                            + "如需资深专家分析请点下方确认"
                                                        ).strip(" ·"),
                                                    }
                                                )
                                            handled_external = True
                                        else:
                                            # Step 6：专家深度（检查管理员专家免确认开关）
                                            amb_admin = _check_ambiguous_submit("expert")
                                            admin_auto_reserved = False
                                            if amb_admin:
                                                amb_adm_txt = (
                                                    f" · 上一笔同范围云端请求（请求号 {amb_admin}）"
                                                    "受理与费用状态待核，为防重复扣费暂未重复提交，"
                                                    "已先直出本机账本数字"
                                                )
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "local_free",
                                                        "disclosure": (
                                                            draft.disclosure + amb_adm_txt
                                                        ).strip(" ·"),
                                                    }
                                                )
                                                handled_external = True
                                            elif (
                                                adv_cfg.admin_auto_expert_enabled
                                                and viewer.role in {"boss", "admin"}
                                                and adv_cfg.admin_auto_expert_daily_cap > 0
                                            ):
                                                with rls_session(
                                                    eff_viewer.tenant_id,
                                                    eff_viewer.user_id,
                                                    rls_role,
                                                    engine=app_engine(),
                                                ) as a_sess:
                                                    ca = _cloud_advisor
                                                    admin_auto_reserved = bool(
                                                        ca.try_reserve_local_admin_auto_expert_cap(
                                                            a_sess,
                                                            tenant_id=eff_viewer.tenant_id,
                                                            user_id=eff_viewer.user_id,
                                                            credits_delta=exp_price,
                                                            admin_auto_cap=adv_cfg.admin_auto_expert_daily_cap,
                                                            total_daily_cap=adv_cfg.per_user_daily_credit_cap,
                                                            std_tariff=std_price,
                                                            exp_tariff=exp_price,
                                                        )
                                                    )
                                                    if not admin_auto_reserved:
                                                        with contextlib.suppress(Exception):
                                                            daily_used = (
                                                                ca.get_user_daily_credits_used(
                                                                    a_sess,
                                                                    eff_viewer.tenant_id,
                                                                    eff_viewer.user_id,
                                                                    std_tariff=std_price,
                                                                    exp_tariff=exp_price,
                                                                )
                                                            )
                                            if handled_external:
                                                pass
                                            elif admin_auto_reserved:
                                                req_id = f"zkreq_{secrets.token_hex(16)}"
                                                int_msg_id = f"auto_{secrets.token_hex(12)}"
                                                int_tok = _cloud_advisor.issue_confirm_token(
                                                    tenant_id=eff_viewer.tenant_id,
                                                    user_id=eff_viewer.user_id,
                                                    principal_id=adv_cfg.principal_id,
                                                    message_id=int_msg_id,
                                                    signal_hash=signal_hash,
                                                    config_version=cfg_version,
                                                    chosen_tier="expert",
                                                    config_dir=config_dir,
                                                )
                                                with rls_session(
                                                    eff_viewer.tenant_id,
                                                    eff_viewer.user_id,
                                                    rls_role,
                                                    engine=app_engine(),
                                                ) as tok_sess:
                                                    tok_ok, _ = (
                                                        _cloud_advisor.verify_and_consume_confirm_token(
                                                            tok_sess,
                                                            tenant_id=eff_viewer.tenant_id,
                                                            user_id=eff_viewer.user_id,
                                                            principal_id=adv_cfg.principal_id,
                                                            message_id=int_msg_id,
                                                            signal_hash=signal_hash,
                                                            config_version=cfg_version,
                                                            chosen_tier="expert",
                                                            token=int_tok,
                                                            req_id=req_id,
                                                            config_dir=config_dir,
                                                        )
                                                    )
                                                if not tok_ok:
                                                    with (
                                                        contextlib.suppress(Exception),
                                                        rls_session(
                                                            eff_viewer.tenant_id,
                                                            eff_viewer.user_id,
                                                            rls_role,
                                                            engine=app_engine(),
                                                        ) as ref_sess,
                                                    ):
                                                        _cloud_advisor.refund_local_admin_auto_expert_cap(
                                                            ref_sess,
                                                            tenant_id=eff_viewer.tenant_id,
                                                            user_id=eff_viewer.user_id,
                                                            credits_delta=exp_price,
                                                        )
                                                    result = draft.model_copy(
                                                        update={
                                                            "route_decision": "confirm_expert",
                                                            "cloud_cta": _make_confirm_cta(
                                                                reason=route_res.reason
                                                            ),
                                                        }
                                                    )
                                                    handled_external = True
                                                else:
                                                    try:
                                                        with rls_session(
                                                            eff_viewer.tenant_id,
                                                            eff_viewer.user_id,
                                                            rls_role,
                                                            engine=app_engine(),
                                                        ) as job_sess:
                                                            ca = _cloud_advisor
                                                            sub = ca.submit_cloud_advisor_job(
                                                                job_sess,
                                                                viewer=eff_viewer,
                                                                cfg=adv_cfg,
                                                                local_draft=draft,
                                                                mode="expert",
                                                                config_dir=config_dir,
                                                                req_id=req_id,
                                                                protocol_version=proto_ver,
                                                                expected_config_version=cfg_version,
                                                                trigger_source="admin_auto_expert",
                                                                client_js_build=raw_client_build,
                                                                data_scope_hash=data_scope_hash,
                                                                signal_hash=signal_hash,
                                                                cloud_content_epoch=content_epoch,
                                                                data_import_epoch=data_import_epoch,
                                                                reserved_admin_auto_expert_credits=exp_price,
                                                                followup_focus=eff_followup_focus,
                                                                orig_filters=top_orig_filters,
                                                            )
                                                        trig_admin = "admin_auto_expert"
                                                        eng_pend = "cloud_expert_pending"
                                                        result = draft.model_copy(
                                                            update={
                                                                "engine_mode": eng_pend,
                                                                "cloud_job_id": str(
                                                                    sub.get("cloud_job_id") or ""
                                                                )
                                                                or None,
                                                                "cloud_job_token": sub["job_token"],
                                                                "cloud_poll_after_ms": sub[
                                                                    "poll_after_ms"
                                                                ],
                                                                "cloud_actual_tier": "expert",
                                                                "cloud_trigger_source": trig_admin,
                                                                "route_decision": trig_admin,
                                                                "disclosure": (
                                                                    draft.disclosure
                                                                    + " · 专家团会诊中，稍候呈现"
                                                                ).strip(" ·"),
                                                            }
                                                        )
                                                        handled_external = True
                                                    except (
                                                        _cloud_advisor.CloudAdvisorError
                                                    ) as c_exc:
                                                        result = _handle_cloud_err(
                                                            c_exc,
                                                            silent_auto_standard=False,
                                                            refund_admin_exp=exp_price,
                                                        )
                                                        handled_external = True
                                                    except HTTPException:
                                                        _refund_reserved_caps(
                                                            refund_admin_exp=exp_price
                                                        )
                                                        raise
                                                    except Exception as exc:
                                                        result = _handle_unexpected_cloud_err(
                                                            exc, refund_admin_exp=exp_price
                                                        )
                                                        handled_external = True
                                            else:
                                                # 默认零静默扣 50 分：先出本机数 + 确认条
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "confirm_expert",
                                                        "cloud_cta": _make_confirm_cta(
                                                            reason=route_res.reason
                                                        ),
                                                        "disclosure": (
                                                            draft.disclosure
                                                            + " · 已先直出本机账本数字，"
                                                            + "如需专家团会诊请点下方确认"
                                                        ).strip(" ·"),
                                                    }
                                                )
                                                handled_external = True
                    elif want_byok and has_signal and not pre_turn.is_chitchat_or_empty:
                        byok_skip = bool(turn_forbid_remote or turn_forbid_paid)
                        if not byok_skip and channel == "auto":
                            byok_route = _advisor_router.route_advisor_message(
                                body.message,
                                intent=draft.intent,
                                prev_intent=body.prev_intent,
                                prev_turn_age_seconds=pre_turn_age_sec,
                                cloud_sensitive_signal_waiver=adv_cfg.cloud_sensitive_signal_waiver,
                                explicit_channel=channel,
                                forbid_remote=turn_forbid_remote,
                                forbid_paid=turn_forbid_paid,
                            )
                            if (
                                byok_route.decision == "local_free"
                                and not _advisor_router.should_auto_fallback_to_byok(
                                    body.message, byok_route
                                )
                            ):
                                byok_skip = True
                        if byok_skip:
                            result = draft.model_copy(update={"route_decision": "local_free"})
                        else:
                            result = _cloud_advisor.run_byok_advisor_reply(
                                viewer=eff_viewer,
                                authenticated_role=viewer.role,
                                lens_switched=lens_switched,
                                cfg=adv_cfg,
                                local_draft=draft,
                                intent=draft.intent,
                                user_message=body.message,
                                config_dir=config_dir,
                            )
                        handled_external = True

                if not handled_external:
                    if (
                        lens_switched
                        and channel in {"byok", "cloud_standard", "cloud_expert"}
                        and not turn_forbid_remote
                        and not turn_forbid_paid
                        and not pre_turn.is_chitchat_or_empty
                        and draft.engine_mode != "permission_denied"
                        and has_signal
                    ):
                        ch_zh = "自配大模型" if channel == "byok" else "云端专家"
                        result = draft.model_copy(
                            update={
                                "route_decision": "local_free",
                                "disclosure": (
                                    f"{draft.disclosure} · 切换视角预演模式下暂不调用{ch_zh}，"
                                    "已直出本机确定性结论"
                                ).strip(" ·"),
                            }
                        )
                    elif (
                        not eff_allow_polish
                        or polish_ctx is None
                        or pre_turn.is_chitchat_or_empty
                        or (not has_signal and channel != "local")
                    ):
                        result = (
                            draft.model_copy(update={"route_decision": "local_free"})
                            if (turn_forbid_remote or turn_forbid_paid or channel == "local")
                            else draft
                        )
                    else:
                        remaining = ADVISOR_TOTAL_DEADLINE_SECONDS - (time.monotonic() - t0)
                        result = maybe_polish_advisor_reply(
                            draft,
                            polish_ctx,
                            timeout_seconds=remaining,
                            authenticated_role=viewer.role,
                        )
                if result.query_scope is not None and (
                    sticky_forbid_remote or sticky_forbid_paid or sticky_forbid_polish
                ):
                    result = result.model_copy(
                        update={
                            "query_scope": result.query_scope.model_copy(
                                update={
                                    "forbid_remote": sticky_forbid_remote,
                                    "forbid_paid": sticky_forbid_paid,
                                    "forbid_polish": sticky_forbid_polish,
                                }
                            )
                        }
                    )
                # 四层增长诊断在正式非只读会话下写入不可变快照，供一线直接在对话框一键三态反馈
                if (
                    polish_ctx is not None
                    and polish_ctx.diagnosis_snapshot_candidate is not None
                    and not eff_viewer.is_demo
                    and not eff_viewer.read_only_token
                ):
                    primary_rep, snap_obs_date = polish_ctx.diagnosis_snapshot_candidate
                    with rls_session(
                        eff_viewer.tenant_id,
                        eff_viewer.user_id,
                        rls_role,
                        engine=app_engine(),
                    ) as write_sess:
                        snap_meta = record_diagnosis_snapshot_db(
                            write_sess,
                            eff_viewer.tenant_id,
                            primary_rep,
                            observation_date=snap_obs_date,
                            created_by=eff_viewer.user_id,
                            created_by_role=eff_viewer.role,
                        )
                    result = result.model_copy(
                        update={
                            "diagnosis_snapshot_id": str(snap_meta["snapshot_id"]),
                            "diagnosis_skill_id": str(snap_meta["skill_id"]),
                            "diagnosis_as_of_date": snap_obs_date.isoformat(),
                        }
                    )
                result = finalize_advisor_response_for_delivery(
                    result,
                    viewer_role=viewer.role,
                    effective_role=eff_viewer.role,
                    skip_text_scan=(
                        result.engine_mode == "permission_denied"
                        or (result.engine_mode == "deterministic" and draft.intent == "help")
                    ),
                    authoritative_company_rules=getattr(
                        draft, "_authoritative_company_rules", None
                    ),
                    fallback_draft=draft,
                )
        except AdvisorRateLimitError as exc:
            raise HTTPException(
                429,
                str(exc),
                headers={"Retry-After": str(exc.retry_after_seconds)},
            ) from None
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except OperationalError as exc:
            msg = str(exc).lower()
            if "statement timeout" in msg or "canceling statement" in msg or "querycanceled" in msg:
                raise HTTPException(504, "参谋查询超时，请缩小时间区间后重试") from None
            raise
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.post("/api/workbench/advisor/chat", response_model=AdvisorChatResponse)
    def api_advisor_chat(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        f: FilterDep,
        body: AdvisorChatRequest,
        demo: int = 0,
    ) -> AdvisorChatResponse:
        request_context = _AdvisorRequestContext(
            timeout_seconds=_advisor_harness.HARNESS_TOTAL_DEADLINE_SECONDS
        )
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        request.state._smb_resolved_viewer = (viewer, demo)
        require_roles(viewer, ALL_ROLES, label="啄客AI 参谋问答")
        require_same_origin(request, require_csrf_header=True)
        turn, owns_turn = _claim_advisor_turn(viewer, request, body)
        if not owns_turn:
            assert turn is not None
            with _advisor_turn_wait_scope():
                result = _await_advisor_turn(turn)
            response.headers["Cache-Control"] = "no-store"
            return result
        try:
            result = _advisor_chat_impl(
                request,
                response,
                credentials,
                f,
                body,
                demo,
                request_context=request_context,
            )
            if turn is not None:
                _complete_advisor_turn(turn, result)
        except _RequestDeadline:
            if turn is not None:
                _fail_advisor_turn(turn, 504, "参谋查询超时，请缩小时间区间后重试")
            raise HTTPException(504, "参谋查询超时，请缩小时间区间后重试") from None
        except HTTPException as exc:
            if turn is not None:
                _fail_advisor_turn(
                    turn, exc.status_code, _http_detail_text(exc.detail), exc.headers
                )
            raise
        except AdvisorRateLimitError as exc:
            if turn is not None:
                _fail_advisor_turn(
                    turn,
                    429,
                    str(exc),
                    {"Retry-After": str(exc.retry_after_seconds)},
                )
            raise
        except Exception:
            if turn is not None:
                _fail_advisor_turn(turn, 500, "参谋查询失败，请稍后重试")
            raise
        finally:
            if turn is not None and not turn.done.is_set():
                if body.request_id:
                    with _ADVISOR_TURN_LOCK:
                        _ADVISOR_TURN_RECORDS.pop(
                            (viewer.tenant_id, viewer.user_id, body.request_id), None
                        )
                _fail_advisor_turn(turn, 499, "参谋请求已中断")
        return result

    @router.post("/api/workbench/advisor/chat/stream")
    def api_advisor_chat_stream(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        body: AdvisorChatRequest,
        demo: int = 0,
    ) -> StreamingResponse:
        """流式参谋问答（SSE）：与同步 /chat 共用同一实现、门禁与 request ID 幂等记录。"""
        request_context = _AdvisorRequestContext(
            timeout_seconds=_advisor_harness.HARNESS_TOTAL_DEADLINE_SECONDS
        )
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        request.state._smb_resolved_viewer = (viewer, demo)
        require_roles(viewer, ALL_ROLES, label="啄客AI 参谋问答")
        require_same_origin(request, require_csrf_header=True)
        if not viewer.is_demo and body.role_lens:
            try:
                resolve_effective_role_lens(viewer.role, body.role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
        turn, owns_turn = _claim_advisor_turn(viewer, request, body)
        client_ip = request.client.host if request.client else "unknown"
        build_current = bool(is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)))
        stream_headers: dict[str, str] = {
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        }
        if not build_current:
            expected_build = get_cockpit_build_hash()
            stream_headers[COCKPIT_ASSETS_STALE_HEADER] = "1"
            stream_headers[COCKPIT_BUILD_EXPECTED_HEADER] = expected_build
        if not owns_turn:
            assert turn is not None
            if turn.done.is_set():
                terminal = _advisor_turn_terminal_event(turn)

                def _completed_replay() -> Iterator[str]:
                    yield _advisor_harness.format_sse_event(terminal)

                return StreamingResponse(
                    _completed_replay(), media_type="text/event-stream", headers=stream_headers
                )
            _acquire_advisor_turn_waiter()
            waiter_cancelled = threading.Event()

            def _waiting_replay() -> Iterator[str]:
                deadline = time.monotonic() + _ADVISOR_TURN_WAIT_SECONDS
                next_heartbeat = time.monotonic() + _SSE_HEARTBEAT_SECONDS
                try:
                    while not turn.done.is_set() and not waiter_cancelled.is_set():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            yield _advisor_harness.format_sse_event(
                                {
                                    "type": "error",
                                    "status": 409,
                                    "message": (
                                        "相同提问仍在执行，请稍后使用同一 request ID 取回结果"
                                    ),
                                }
                            )
                            return
                        wait_seconds = min(
                            0.1, remaining, max(0.001, next_heartbeat - time.monotonic())
                        )
                        if turn.done.wait(wait_seconds):
                            break
                        now = time.monotonic()
                        if now >= next_heartbeat and not waiter_cancelled.is_set():
                            yield ": keep-alive\n\n"
                            next_heartbeat = now + _SSE_HEARTBEAT_SECONDS
                    if not waiter_cancelled.is_set():
                        yield _advisor_harness.format_sse_event(_advisor_turn_terminal_event(turn))
                finally:
                    _ADVISOR_TURN_WAITER_SLOTS.release()

            try:
                replay_response = _AdvisorStreamingResponse(
                    _waiting_replay(),
                    media_type="text/event-stream",
                    headers=stream_headers,
                    on_disconnect=waiter_cancelled.set,
                )
            except BaseException:
                _ADVISOR_TURN_WAITER_SLOTS.release()
                raise
            return replay_response
        slot: Any = None
        if owns_turn:
            try:
                slot = advisor_request_slot(viewer.tenant_id, viewer.user_id, client_ip)
                slot.__enter__()
            except AdvisorRateLimitError as exc:
                if turn is not None:
                    _fail_advisor_turn(
                        turn, 429, str(exc), {"Retry-After": str(exc.retry_after_seconds)}
                    )
                raise HTTPException(
                    429,
                    str(exc),
                    headers={"Retry-After": str(exc.retry_after_seconds)},
                ) from None
            except BaseException:
                if turn is not None:
                    _fail_advisor_turn(turn, 500, "参谋查询失败，请稍后重试")
                raise

        events = _SseEventBuffer()

        def _worker() -> None:
            result: AdvisorChatResponse | None = None
            failure: tuple[int, str, dict[str, str]] | None = None
            terminal: dict[str, Any] | None = None
            try:
                if owns_turn:
                    result = _advisor_chat_impl(
                        request,
                        Response(),
                        credentials,
                        f,
                        body,
                        demo,
                        event_sink=events.put,
                        allow_harness=True,
                        slot_preheld=True,
                        request_context=request_context,
                    )
                else:
                    assert turn is not None
                    result = _await_advisor_turn(turn)
                terminal = {"type": "final", "response": result.model_dump(mode="json")}
            except _advisor_harness._HarnessCancelled:
                failure = (499, "客户端已断开，本轮参谋查询已取消", {})
                terminal = None
            except _RequestDeadline:
                message = "参谋查询超时，请缩小时间区间后重试"
                failure = (504, message, {})
                terminal = {"type": "error", "status": 504, "message": message}
            except HTTPException as exc:
                message = _http_detail_text(exc.detail)
                failure = (exc.status_code, message, dict(exc.headers or {}))
                terminal = {"type": "error", "status": exc.status_code, "message": message}
            except AdvisorRateLimitError as exc:
                message = str(exc)
                failure = (
                    429,
                    message,
                    {"Retry-After": str(exc.retry_after_seconds)},
                )
                terminal = {"type": "error", "status": 429, "message": message}
            except PermissionError as exc:
                message = str(exc)
                failure = (403, message, {})
                terminal = {"type": "error", "status": 403, "message": message}
            except Exception:
                logger.warning("流式参谋问答异常，已通过 SSE error 事件告知前端", exc_info=True)
                message = "参谋查询失败，请稍后重试"
                failure = (500, message, {})
                terminal = {"type": "error", "status": 500, "message": message}
            finally:
                try:
                    if slot is not None:
                        slot.__exit__(None, None, None)
                finally:
                    cancelled = request_context.cancelled.is_set()
                    if owns_turn and turn is not None:
                        if cancelled:
                            _fail_advisor_turn(turn, 499, "客户端已断开，本轮参谋查询已取消")
                        elif result is not None:
                            _complete_advisor_turn(turn, result)
                        else:
                            error_status, error_message, error_headers = failure or (
                                500,
                                "参谋查询失败，请稍后重试",
                                {},
                            )
                            _fail_advisor_turn(turn, error_status, error_message, error_headers)
                    if cancelled:
                        events.abort()
                    else:
                        events.finish(
                            terminal
                            or {
                                "type": "error",
                                "status": 500,
                                "message": "参谋查询失败，请稍后重试",
                            }
                        )

        try:
            threading.Thread(target=_worker, name="advisor-chat-stream", daemon=True).start()
        except BaseException as exc:
            if slot is not None:
                slot.__exit__(type(exc), exc, exc.__traceback__)
            if owns_turn and turn is not None:
                _fail_advisor_turn(turn, 500, "参谋查询失败，请稍后重试")
            raise

        def _stream() -> Iterator[str]:
            while True:
                try:
                    stream_ev = events.get(timeout=_SSE_HEARTBEAT_SECONDS)
                except queue.Empty:
                    yield ": keep-alive\n\n"
                    continue
                if stream_ev is None:
                    break
                yield _advisor_harness.format_sse_event(stream_ev)

        return _AdvisorStreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers=stream_headers,
            on_disconnect=request_context.cancel,
        )

    # ==========================================================================
    # 啄客AI 云端专家智囊团与客户自配模型（BYOK）专用接口（仅对话窗口登录态可见）
    # ==========================================================================

    @router.get("/api/workbench/advisor/cloud/status")
    def api_advisor_cloud_status(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
        role_lens: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="云端专家参谋状态")
        lens_switched = False
        eff_viewer = viewer
        if not viewer.is_demo and role_lens:
            try:
                eff_lens, lens_switched = resolve_effective_role_lens(viewer.role, role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if lens_switched:
                eff_viewer = replace(viewer, role=eff_lens)
        response.headers["Cache-Control"] = "no-store"
        expected_build = get_cockpit_build_hash()
        raw_client_build = request.headers.get(COCKPIT_BUILD_HEADER)
        if (raw_client_build is not None or request.headers.get("X-SMB-CSRF") == "1") and (
            not is_cockpit_build_current(raw_client_build)
        ):
            response.headers[COCKPIT_ASSETS_STALE_HEADER] = "1"
            response.headers[COCKPIT_BUILD_EXPECTED_HEADER] = expected_build
        if (
            viewer.is_demo
            or eff_viewer.role == "sales"
            or lens_switched
            or viewer.auth_method != "session"
        ):
            promo = _cloud_advisor.load_advisor_channel_promo(
                manifest_url="", tenant_id=viewer.tenant_id, config_dir=config_dir
            )
            return {
                "eligible_for_cloud": False,
                "can_manage": False,
                "cloud_enabled": False,
                "activated": False,
                "byok_enabled": False,
                "byok_harness_enabled": False,
                "byok_harness_consent_at": "",
                "expert_membership": {
                    "status": "inactive",
                    "enabled": False,
                    "mcp_mounted": False,
                    "plan_label": "新经销快消专家智囊订阅会员",
                    "expires_date": "",
                    "days_remaining": None,
                    "tools": list(_expert_membership.EXPERT_MCP_CATALOG),
                },
                "cockpit_build": expected_build,
                "tariffs": _cloud_advisor.resolve_live_tariffs(None),
                "promo": promo,
                "byok_providers": _cloud_advisor.ALLOWED_BYOK_PROVIDERS,
            }
        harness_cfg = _advisor_harness.load_harness_settings(viewer.tenant_id, config_dir)
        promo = _cloud_advisor.load_advisor_channel_promo(
            tenant_id=viewer.tenant_id, config_dir=config_dir
        )
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
            daily_used = _cloud_advisor.get_user_daily_credits_used(
                session, viewer.tenant_id, viewer.user_id
            )
            daily_detail = {
                "credits_used": daily_used,
                "auto_standard_credits_used": 0,
                "admin_auto_expert_credits_used": 0,
            }
            with contextlib.suppress(Exception):
                daily_detail = _cloud_advisor.get_user_daily_usage_detail(
                    session, viewer.tenant_id, viewer.user_id
                )
        wallet_from_cache = True
        wallet = _cloud_advisor.get_cached_wallet_metadata(viewer.tenant_id, max_age_seconds=30.0)
        if wallet is None:
            wallet_from_cache = False
            wallet = _cloud_advisor.fetch_cloud_wallet(cfg, config_dir=config_dir, timeout=2.5)
        can_manage = viewer.role in {"boss", "admin"} and not viewer.read_only_token
        if wallet is not None and not wallet_from_cache:
            _cloud_advisor.cache_wallet_metadata_in_memory(viewer.tenant_id, wallet)
            if can_manage:
                with (
                    contextlib.suppress(Exception),
                    rls_session(
                        viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
                    ) as sync_sess,
                ):
                    _cloud_advisor.sync_cloud_wallet_metadata(
                        sync_sess, tenant_id=viewer.tenant_id, wallet=wallet
                    )
        billing_policy = _cloud_advisor.resolve_live_billing_policy(wallet, cfg)
        byok_key = ""
        byok_secret_error = ""
        try:
            byok_key = _cloud_advisor.read_tenant_byok_secret(
                viewer.tenant_id, config_dir=config_dir
            )
        except _cloud_advisor.CloudAdvisorError as exc:
            byok_secret_error = exc.message if can_manage else ""
        membership_view = _expert_membership.resolve_expert_membership_view(
            tenant_id=viewer.tenant_id, cfg=cfg, promo=promo, config_dir=config_dir
        )
        return {
            "eligible_for_cloud": viewer.role in cfg.allowed_roles and not viewer.read_only_token,
            "can_manage": can_manage,
            "cloud_enabled": cfg.cloud_enabled,
            "activated": bool(cfg.instance_id and cfg.activated_at),
            "expert_membership": membership_view.to_public_dict(),
            "cockpit_build": expected_build,
            "tariffs": _cloud_advisor.resolve_live_tariffs(wallet, cfg),
            "billing_policy": billing_policy,
            "cloud_base_url": cfg.cloud_base_url or promo.get("cloud_base_url", ""),
            "cloud_url_status": (
                "configured"
                if cfg.cloud_base_url
                else str(promo.get("manifest_status") or "unconfigured")
            ),
            "cloud_url_hint": "" if cfg.cloud_base_url else str(promo.get("manifest_hint") or ""),
            "privacy_tier": cfg.privacy_tier,
            "cloud_sensitive_signal_waiver": cfg.cloud_sensitive_signal_waiver,
            "allowed_roles": list(cfg.allowed_roles),
            "per_user_daily_credit_cap": cfg.per_user_daily_credit_cap,
            "daily_credits_used": daily_used,
            "daily_usage_detail": daily_detail,
            "admin_auto_expert_enabled": cfg.admin_auto_expert_enabled,
            "admin_auto_expert_daily_cap": cfg.admin_auto_expert_daily_cap,
            "wallet": wallet,
            "byok_enabled": cfg.byok_enabled,
            "byok_provider": cfg.byok_provider,
            "byok_base_url": cfg.byok_base_url,
            "byok_model": cfg.byok_model,
            "byok_has_api_key": bool(byok_key),
            "byok_secret_error": byok_secret_error,
            "byok_allow_local_ollama": cfg.byok_allow_local_ollama,
            # WO-60：智能工具查账对外按「生效态」呈现（BYOK 开启 + 已启用 + 已勾选明文外发知情同意）
            "byok_harness_enabled": _harness_effectively_enabled(cfg, harness_cfg),
            "byok_harness_consent_at": harness_cfg.consent_accepted_at,
            "promo": promo,
            "byok_providers": _cloud_advisor.ALLOWED_BYOK_PROVIDERS,
        }

    @router.get("/api/workbench/advisor/cloud/jobs-recent")
    def api_advisor_cloud_recent_jobs(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
        role_lens: str | None = None,
        cursor: str | None = Query(default=None, max_length=256),
        limit: int = Query(default=5, ge=1, le=20),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        response.headers["Cache-Control"] = "no-store"
        lens_switched = False
        eff_viewer = viewer
        if not viewer.is_demo and role_lens:
            try:
                eff_lens, lens_switched = resolve_effective_role_lens(viewer.role, role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if lens_switched:
                eff_viewer = replace(viewer, role=eff_lens)
        if (
            viewer.is_demo
            or viewer.auth_method != "session"
            or viewer.read_only_token
            or eff_viewer.role == "sales"
            or lens_switched
        ):
            return {"items": [], "has_more": False, "next_cursor": None}
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
            return _cloud_advisor.list_recoverable_cloud_advisor_jobs(
                session,
                viewer=eff_viewer,
                cfg=cfg,
                config_dir=config_dir,
                cursor=cursor,
                limit=limit,
            )

    @router.get("/api/workbench/advisor/cloud/jobs/{job_token}")
    def api_advisor_cloud_poll_job(
        job_token: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
        role_lens: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer)
        lens_switched = False
        eff_viewer = viewer
        if role_lens:
            try:
                eff_lens, lens_switched = resolve_effective_role_lens(viewer.role, role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if lens_switched:
                eff_viewer = replace(viewer, role=eff_lens)
        if viewer.auth_method != "session" or viewer.read_only_token or viewer.role == "sales":
            raise HTTPException(404, "任务不存在")
        if lens_switched or eff_viewer.role == "sales":
            raise HTTPException(403, "当前处于受限角色视角，已暂停取回更高权限的云端专家任务")
        response.headers["Cache-Control"] = "no-store"
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
            try:
                res = _cloud_advisor.poll_cloud_advisor_job(
                    session,
                    viewer=eff_viewer,
                    cfg=cfg,
                    job_token=job_token,
                    config_dir=config_dir,
                    defer_post_commit_ack=True,
                )
            except _cloud_advisor.CloudAdvisorError as exc:
                raise HTTPException(exc.status_code, exc.message) from None
        # 步骤 ② 的明文持久化已在 rls_session 退出时彻底 COMMIT；此后无锁执行 ③ 发 ACK → ④ 擦除私钥
        post_ack = res.pop("_post_commit_ack", None)
        if isinstance(post_ack, dict) and post_ack.get("cloud_job_id") and post_ack.get("tok_hash"):
            acked = False
            with contextlib.suppress(Exception):
                acked = _cloud_advisor.finalize_cloud_advisor_job_delivery(
                    cfg,
                    tenant_id=viewer.tenant_id,
                    owner_user_id=viewer.user_id,
                    tok_hash=str(post_ack["tok_hash"]),
                    cloud_job_id=str(post_ack["cloud_job_id"]),
                    config_dir=config_dir,
                )
            res["acked"] = acked
            if acked:
                with (
                    contextlib.suppress(Exception),
                    rls_session(
                        viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
                    ) as ack_sess,
                ):
                    ack_sess.execute(
                        text(
                            "UPDATE sys_cloud_advisor_jobs "
                            "SET acked_at = now() WHERE job_token_hash = :h"
                        ),
                        {"h": str(post_ack["tok_hash"])},
                    )
        return res

    @router.post("/api/workbench/advisor/cloud/activate")
    def api_advisor_cloud_activate(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorActivateRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="激活云端专家智囊团")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话执行激活操作")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        promo = _cloud_advisor.load_advisor_channel_promo(
            tenant_id=viewer.tenant_id, config_dir=config_dir
        )
        eff_base = body.cloud_base_url.strip() or str(promo.get("cloud_base_url") or "")
        if not eff_base:
            m_status = str(promo.get("manifest_status") or "unconfigured")
            m_hint = str(promo.get("manifest_hint") or "").strip()
            http_st = 403 if m_status == "zero_egress_locked" else 400
            raise HTTPException(
                http_st,
                m_hint
                or (
                    f"尚未配置云端服务地址（原因：{m_status}），"
                    "请手动填写官方云端服务地址或核对安装包 runtime.env 配置"
                ),
            )
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return _cloud_advisor.activate_cloud_advisor(
                    session,
                    tenant_id=viewer.tenant_id,
                    actor_user_id=viewer.user_id,
                    activation_code=body.activation_code,
                    cloud_base_url=eff_base,
                    consent_accepted=body.consent_accepted,
                    display_label=body.display_label,
                    config_dir=config_dir,
                )
            except _cloud_advisor.CloudAdvisorError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

    @router.post("/api/workbench/advisor/cloud/redeem")
    def api_advisor_cloud_redeem(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorRedeemRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="兑换云端专家积分充值码")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话执行充值操作")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
        try:
            return _cloud_advisor.redeem_cloud_topup(
                cfg, topup_code=body.topup_code, config_dir=config_dir
            )
        except _cloud_advisor.CloudAdvisorError as exc:
            raise HTTPException(exc.status_code, exc.message) from None

    @router.post("/api/workbench/advisor/cloud/settings")
    def api_advisor_cloud_settings(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorSettingsRequest,
        demo: int = 0,
        role_lens: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        req_lens = body.role_lens or role_lens
        if req_lens:
            try:
                eff_lens, lens_sw = resolve_effective_role_lens(viewer.role, req_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if lens_sw or eff_lens not in {"boss", "admin"}:
                raise HTTPException(403, "受限视角下禁止修改云端专家参谋配置")
        require_roles(viewer, frozenset({"boss", "admin"}), label="修改云端专家参谋配置")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话修改配置")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            updated = _cloud_advisor.save_cloud_advisor_settings(
                session,
                tenant_id=viewer.tenant_id,
                actor_user_id=viewer.user_id,
                cloud_enabled=body.cloud_enabled,
                cloud_sensitive_signal_waiver=body.cloud_sensitive_signal_waiver,
                allowed_roles=list(body.allowed_roles) if body.allowed_roles is not None else None,
                per_user_daily_credit_cap=body.per_user_daily_credit_cap,
                admin_auto_expert_enabled=body.admin_auto_expert_enabled,
                admin_auto_expert_daily_cap=body.admin_auto_expert_daily_cap,
            )
        return {
            "cloud_enabled": updated.cloud_enabled,
            "cloud_sensitive_signal_waiver": updated.cloud_sensitive_signal_waiver,
            "allowed_roles": list(updated.allowed_roles),
            "per_user_daily_credit_cap": updated.per_user_daily_credit_cap,
            "admin_auto_expert_enabled": updated.admin_auto_expert_enabled,
            "admin_auto_expert_daily_cap": updated.admin_auto_expert_daily_cap,
        }

    @router.post("/api/workbench/advisor/cloud/byok")
    def api_advisor_cloud_byok(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorByokRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="配置自有大模型（BYOK）")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话配置自有大模型")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        if body.enabled and body.harness_enabled and not body.harness_plaintext_consent:
            raise HTTPException(400, _HARNESS_CONSENT_REQUIRED_MESSAGE)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                byok_res = _cloud_advisor.save_byok_config(
                    session,
                    tenant_id=viewer.tenant_id,
                    actor_user_id=viewer.user_id,
                    enabled=body.enabled,
                    provider=body.provider,
                    base_url=body.base_url,
                    model=body.model,
                    api_key=body.api_key,
                    allow_local_ollama=body.allow_local_ollama,
                    allow_freeform_ollama=body.allow_freeform_ollama,
                    allow_loopback_under_zero_egress=body.allow_loopback_under_zero_egress,
                    config_dir=config_dir,
                )
                harness_state = _sync_harness_after_byok(viewer, byok_res, body, config_dir)
            except _cloud_advisor.CloudAdvisorError as exc:
                raise HTTPException(exc.status_code, exc.message) from None
        return {**byok_res, **harness_state}

    @router.post("/api/workbench/advisor/cloud/byok-test")
    def api_advisor_cloud_byok_test(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorByokTestRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="测试自有大模型连通性")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话测试自有大模型")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        preset = _cloud_advisor.ALLOWED_BYOK_PROVIDERS.get(body.provider, {})
        eff_url = body.base_url.strip() or preset.get("base_url", "")
        eff_model = body.model.strip() or preset.get("default_model", "")
        return _cloud_advisor.test_byok_connection(
            tenant_id=viewer.tenant_id,
            base_url=eff_url,
            model=eff_model,
            api_key=body.api_key,
            allow_local_ollama=body.allow_local_ollama,
            allow_loopback_under_zero_egress=body.allow_loopback_under_zero_egress,
            config_dir=config_dir,
        )

    @router.post("/api/workbench/advisor/membership/activate")
    def api_advisor_membership_activate(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: ExpertMembershipActivateRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="激活新经销专家订阅会员 MCP")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话执行会员订阅激活")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        promo = _cloud_advisor.load_advisor_channel_promo(
            tenant_id=viewer.tenant_id, config_dir=config_dir
        )
        eff_mcp_url = body.mcp_base_url.strip() or str(promo.get("cloud_base_url") or "")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
        try:
            view = _expert_membership.activate_or_renew_expert_membership(
                tenant_id=viewer.tenant_id,
                actor_user_id=viewer.user_id,
                subscription_code=body.subscription_code,
                mcp_base_url=eff_mcp_url,
                consent_accepted=body.consent_accepted,
                config_dir=config_dir,
                cfg=cfg,
                require_trusted_verify_host=True,
            )
        except _cloud_advisor.CloudAdvisorError as exc:
            raise HTTPException(exc.status_code, exc.message) from None
        return view.to_public_dict()

    @router.post("/api/workbench/advisor/membership/toggle")
    def api_advisor_membership_toggle(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: ExpertMembershipToggleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="切换新经销专家会员 MCP 挂载")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话修改会员 MCP 设置")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        promo = _cloud_advisor.load_advisor_channel_promo(
            tenant_id=viewer.tenant_id, config_dir=config_dir
        )
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
        try:
            view = _expert_membership.set_expert_membership_enabled(
                tenant_id=viewer.tenant_id,
                actor_user_id=viewer.user_id,
                enabled=body.enabled,
                cfg=cfg,
                promo=promo,
                config_dir=config_dir,
            )
        except _cloud_advisor.CloudAdvisorError as exc:
            raise HTTPException(exc.status_code, exc.message) from None
        return view.to_public_dict()

    @router.get("/api/workbench/knowledge/revocations")
    def api_list_knowledge_revocations(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, frozenset({"boss", "admin"}), label="知识卡本地撤回管理")
        require_not_demo(viewer, label="知识卡本地撤回管理")
        state = load_tenant_revoked_cards(viewer.tenant_id, config_dir)
        return {
            "corrupted": state.corrupted,
            "fail_closed_block_all": state.fail_closed_block_all,
            "warning": state.warning,
            "items": [
                {
                    "card_id": e.card_id,
                    "reason": e.reason,
                    "revoked_by": e.revoked_by,
                    "revoked_at": e.revoked_at,
                }
                for e in sorted(state.revoked_cards.values(), key=lambda x: x.card_id)
            ],
        }

    @router.post("/api/workbench/knowledge/revocations")
    def api_revoke_knowledge_card(
        request: Request,
        credentials: LocalCredentials,
        body: KnowledgeCardRevokeRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, frozenset({"boss", "admin"}), label="知识卡本地撤回管理")
        require_not_demo(viewer, label="知识卡本地撤回管理")
        require_write_allowed(request, viewer)
        require_same_origin(request, require_csrf_header=True)
        try:
            entry = revoke_knowledge_card(
                viewer=viewer,
                card_id=body.card_id,
                reason=body.reason,
                config_dir=config_dir,
            )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {
            "card_id": entry.card_id,
            "reason": entry.reason,
            "revoked_by": entry.revoked_by,
            "revoked_at": entry.revoked_at,
        }

    @router.delete("/api/workbench/knowledge/revocations/{card_id}")
    def api_restore_knowledge_card(
        card_id: str,
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, frozenset({"boss", "admin"}), label="知识卡本地撤回管理")
        require_not_demo(viewer, label="知识卡本地撤回管理")
        require_write_allowed(request, viewer)
        require_same_origin(request, require_csrf_header=True)
        try:
            restored = restore_knowledge_card(
                viewer=viewer,
                card_id=card_id,
                config_dir=config_dir,
            )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"card_id": card_id, "restored": restored}

    register_order_routes(router, config_dir=config_dir, local_identity=local_identity)

    register_target_profit_routes(
        router,
        local_identity=local_identity,
        resolve_filters_fn=_resolve_from_query,
    )

    register_distill_routes(
        router,
        local_identity=local_identity,
        resolve_filters_fn=_resolve_from_query,
    )

    register_module_routes(
        router,
        local_identity=local_identity,
        resolve_filters_fn=_resolve_from_query,
        config_dir=config_dir,
    )

    return router
