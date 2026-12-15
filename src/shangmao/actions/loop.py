"""轻量化信号 -> 策略卡 -> 行动闭环 -> 三级核验 -> 岗位“今日要办”（V2-WO-02）。

安全与审计铁律（响应 Claude Opus 红队审计 P0/P1）：
1. 所有入口强制核验 PG 会话 GUC（app.tenant_id/role/user_id），缺失或不符直接拒绝；
2. 行动归属人不可自决过期或无原因自我否决，closed_by / actor 绑定会话 app.user_id；
3. A 级核验必须核实真实 ERP 单据表存在性 + 30 天内有效时间窗；
   B 级核验由服务端从真实 PG 经营表重算基期与观测期指标，绝不轻信调用方自填数字；
   C 级核验仅白名单字段且强制标明“自报未核”，绝不混同 Level A/B；
4. 信号关闭走 SECURITY DEFINER 跨角色全量计数函数，绝不因调用方 RLS 视野残缺提前关闭原信号；
5. 业务员无直接表写权限，创建与推进本人名下行动一律走 SECURITY DEFINER 受控函数；
6. 资金安全带（sf_01..sf_06）永不因抑制或能力位降级而被永久静默，每次命中均有显式结果与披露；
7. 岗位首页“今日要办”硬上限 daily_push_cap <= 3，防刷屏，受限/折叠一律披露。
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from shangmao.actions.cards import (
    SAFETY_FLOOR_SIGNAL_CODES,
    VALID_OWNER_ROLES,
    VALID_SIGNAL_CODES,
    StrategyCard,
    StrategyCardLibrary,
    expand_capability_bits,
    load_strategy_cards,
)

VALID_ENTITY_TYPES: frozenset[str] = frozenset(
    {"customer", "product", "warehouse", "order", "policy", "campaign", "ledger", "tenant"}
)
VALID_SEVERITIES: frozenset[str] = frozenset({"critical", "high", "medium", "info"})
VALID_SIGNAL_STATUSES: frozenset[str] = frozenset({"open", "acknowledged", "closed", "suppressed"})
VALID_ACTION_STATUSES: frozenset[str] = frozenset(
    {"open", "in_progress", "verified_closed", "rejected", "expired"}
)
TERMINAL_ACTION_STATUSES: frozenset[str] = frozenset({"verified_closed", "rejected", "expired"})

_SEVERITY_RANK: dict[str, int] = {"critical": 0, "high": 1, "medium": 2, "info": 3}

# 与迁移 0014 RLS 白名单完全同源：业务员仅可见以下 6 类非敏感信号
SALES_ALLOWED_SIGNALS: frozenset[str] = frozenset({"S1", "S2", "S3", "S5", "S6", "sf_01"})

# Level A 允许核验的真实 ERP 单据类型与目标表/列映射（schema 限定防 pg_temp 影子表）
LEVEL_A_DOC_TABLES: dict[str, tuple[str, str]] = {
    "sales_order": ("public.std_sales_orders", "doc_no"),
    "purchase_order": ("public.std_purchase_orders", "doc_no"),
    "payment": ("public.std_payments", "doc_no"),
    "return_order": ("public.std_returns", "doc_no"),
    "delivery": ("public.std_deliveries", "doc_no"),
    "policy": ("public.std_policies", "name"),
    "stock_count": ("public.std_stock_counts", "doc_no"),
    "inventory_move": ("public.std_inventory_moves", "doc_no"),
}

_LEVEL_A_ALLOWED_DOC_TYPES_BY_SIGNAL: dict[str, frozenset[str]] = {
    "sf_01": frozenset({"payment"}),
    "sf_02": frozenset({"payment"}),
    "sf_03": frozenset({"stock_count", "inventory_move", "purchase_order"}),
    "sf_04": frozenset({"return_order", "sales_order", "delivery"}),
    "sf_05": frozenset({"policy", "sales_order"}),
    "sf_06": frozenset({"policy", "sales_order", "purchase_order", "inventory_move"}),
    "S1": frozenset({"purchase_order", "inventory_move", "sales_order", "delivery"}),
    "S2": frozenset({"sales_order", "delivery", "inventory_move"}),
    "S4": frozenset({"payment", "policy"}),
}

# Level B 允许服务端重算的真实经营观测指标
LEVEL_B_METRICS: frozenset[str] = frozenset(
    {"active_store_count", "net_sales_cents", "order_count", "return_count"}
)

MAX_DAILY_PUSH_CAP = 3
LEVEL_A_VERIFY_MAX_AGE_DAYS = 30


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须为非空字符串")
    return value.strip()


def _require_optional_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须为整数或 None，收到 {type(value).__name__}")
    return value


def _require_finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限数值")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} 不能为 NaN 或 Inf")
    return num


def _parse_verified_at_date(value: Any) -> tuple[str, date]:
    txt = _require_non_empty_str(value, "verified_at")
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        return txt, dt.date()
    except ValueError:
        try:
            d = date.fromisoformat(txt)
            return txt, d
        except ValueError as exc:
            raise ValueError(f"verified_at 必须为 ISO 日期或时间字符串: {txt!r}") from exc


def _require_rls_session_context(
    session: Session,
    tenant_id: str,
    *,
    expected_role: str | None = None,
    expected_user_id: str | None = None,
    allow_admin_role_lens: bool = False,
) -> tuple[str, str, str]:
    """强制校验 PG 会话 GUC（tenant_id/role/user_id），杜绝脱敏开关伪造或静默空读。"""
    t_id = _require_non_empty_str(tenant_id, "tenant_id")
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
    if (
        expected_role is not None
        and s_role != expected_role
        and not (allow_admin_role_lens and s_role in ("boss", "admin"))
    ):
        raise PermissionError(f"角色上下文不匹配：会话 {s_role!r} != 入参 {expected_role!r}")
    if expected_user_id is not None and s_user != expected_user_id:
        raise PermissionError(f"用户上下文不匹配：会话 {s_user!r} != 入参 {expected_user_id!r}")
    return s_tenant, s_role, s_user


@dataclass(frozen=True)
class SignalEvent:
    signal_id: int
    tenant_id: str
    dedup_key: str
    signal_code: str
    entity_type: str
    entity_id: str
    billing_customer_id: int | None
    rep_user_id: str | None
    severity: str
    title: str
    detail: str
    amount_cents: int | None
    evidence_docs: tuple[str, ...]
    status: str


@dataclass(frozen=True)
class SignalUpsertResult:
    signal_id: int
    status: str
    was_reopened: bool
    disclosure: str | None = None


@dataclass(frozen=True)
class ActionRecord:
    action_id: int
    tenant_id: str
    signal_id: int
    card_id: str
    selected_option: str
    owner_role: str
    owner_user_id: str
    billing_customer_id: int | None
    status: str
    verification_level: str
    verification_evidence: dict[str, Any]
    due_date: date
    closed_at: datetime | None
    closed_by: str | None
    decision_title: str | None = None
    decision_detail: str | None = None
    source_ref: str | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True)
class ActionCloseResult:
    action: ActionRecord
    signal_closed: bool
    remaining_open_actions: int = 0
    disclosures: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoleHomeTodoItem:
    item_kind: str  # "action" | "signal"
    ref_id: int
    signal_code: str
    severity: str
    title: str
    detail: str
    is_overdue: bool
    due_date: date | None
    amount_cents: int | None
    card_id: str | None
    candidate_options: tuple[dict[str, str], ...] = ()
    verification_level: str | None = None
    evidence_docs: tuple[str, ...] = ()
    status: str | None = None
    selected_option: str | None = None
    owner_role: str | None = None
    owner_user_id: str | None = None
    decision_title: str | None = None
    decision_detail: str | None = None


@dataclass(frozen=True)
class RoleHomeReport:
    role: str
    user_id: str
    as_of_date: date
    effective_push_cap: int
    items: tuple[RoleHomeTodoItem, ...]
    overflow_count: int
    disclosures: tuple[str, ...] = field(default_factory=tuple)
    total_count: int = 0


def upsert_signal_event(
    session: Session,
    tenant_id: str,
    *,
    dedup_key: str,
    signal_code: str,
    entity_type: str,
    entity_id: str,
    severity: str,
    title: str,
    detail: str,
    billing_customer_id: int | None = None,
    rep_user_id: str | None = None,
    amount_cents: int | None = None,
    evidence_docs: Iterable[str] = (),
    reopen_if_closed: bool = False,
    preserve_existing_text: bool = False,
) -> SignalUpsertResult:
    """幂等写入经营异常信号。资金安全带（sf_*）永不永久静默，非安全带命中关闭/抑制态时显式披露。"""
    t_id, _role, _user = _require_rls_session_context(session, tenant_id)
    d_key = _require_non_empty_str(dedup_key, "dedup_key")
    s_code = _require_non_empty_str(signal_code, "signal_code")
    if s_code not in VALID_SIGNAL_CODES:
        raise ValueError(f"未注册 signal_code: {s_code!r}")
    e_type = _require_non_empty_str(entity_type, "entity_type")
    if e_type not in VALID_ENTITY_TYPES:
        raise ValueError(f"非法 entity_type: {e_type!r}")
    e_id = _require_non_empty_str(entity_id, "entity_id")
    sev = _require_non_empty_str(severity, "severity")
    if sev not in VALID_SEVERITIES:
        raise ValueError(f"非法 severity: {sev!r}")
    clean_title = _require_non_empty_str(title, "title")
    clean_detail = _require_non_empty_str(detail, "detail")
    bc_id = _require_optional_int(billing_customer_id, "billing_customer_id")
    amt = _require_optional_int(amount_cents, "amount_cents")
    rep = rep_user_id.strip() if isinstance(rep_user_id, str) and rep_user_id.strip() else None
    docs = [str(d).strip() for d in evidence_docs if str(d).strip()]

    prev = (
        session.execute(
            text(
                "SELECT signal_id, status, suppressed_until"
                " FROM sig_signal_events"
                " WHERE tenant_id = :t AND dedup_key = :dk FOR UPDATE"
            ),
            {"t": t_id, "dk": d_key},
        )
        .mappings()
        .first()
    )

    is_sf = s_code in SAFETY_FLOOR_SIGNAL_CODES
    if is_sf:
        # 安全带（sf_*）永不永久静默，每次检出强制重开并清零抑制
        status_expr = "'open'"
        suppressed_expr = "NULL"
    elif reopen_if_closed:
        # 复发场景：重开已 closed 信号，同时仍严格尊重未到期的手动抑制窗口
        status_expr = (
            "CASE"
            " WHEN sig_signal_events.status = 'suppressed'"
            "  AND sig_signal_events.suppressed_until > now() THEN 'suppressed'"
            " ELSE 'open' END"
        )
        suppressed_expr = (
            "CASE"
            " WHEN sig_signal_events.status = 'suppressed'"
            "  AND sig_signal_events.suppressed_until > now()"
            "  THEN sig_signal_events.suppressed_until"
            " ELSE NULL END"
        )
    else:
        # 抑制期满自动重开；抑制期内或已关闭保持原状并由下方产出披露
        status_expr = (
            "CASE"
            " WHEN sig_signal_events.status = 'suppressed'"
            "  AND (sig_signal_events.suppressed_until IS NULL"
            "       OR sig_signal_events.suppressed_until <= now()) THEN 'open'"
            " WHEN sig_signal_events.status IN ('closed', 'suppressed')"
            "  THEN sig_signal_events.status"
            " ELSE 'open' END"
        )
        suppressed_expr = (
            "CASE"
            " WHEN sig_signal_events.status = 'suppressed'"
            "  AND sig_signal_events.suppressed_until > now()"
            "  THEN sig_signal_events.suppressed_until"
            " ELSE NULL END"
        )

    title_expr = "sig_signal_events.title" if preserve_existing_text else "EXCLUDED.title"
    detail_expr = "sig_signal_events.detail" if preserve_existing_text else "EXCLUDED.detail"

    row = (
        session.execute(
            text(
                f"""
INSERT INTO sig_signal_events (
    tenant_id, dedup_key, signal_code, entity_type, entity_id,
    billing_customer_id, rep_user_id, severity, title, detail,
    amount_cents, evidence_docs, status
) VALUES (
    :t, :dk, :sc, :et, :ei,
    :bc, :rep, :sev, :title, :detail,
    :amt, CAST(:docs AS jsonb), 'open'
)
ON CONFLICT (tenant_id, dedup_key) DO UPDATE SET
    severity = EXCLUDED.severity,
    title = {title_expr},
    detail = {detail_expr},
    amount_cents = EXCLUDED.amount_cents,
    evidence_docs = EXCLUDED.evidence_docs,
    billing_customer_id = EXCLUDED.billing_customer_id,
    rep_user_id = EXCLUDED.rep_user_id,
    status = {status_expr},
    suppressed_until = {suppressed_expr},
    detected_at = now(),
    updated_at = now()
RETURNING signal_id, status
"""
            ),
            {
                "t": t_id,
                "dk": d_key,
                "sc": s_code,
                "et": e_type,
                "ei": e_id,
                "bc": bc_id,
                "rep": rep,
                "sev": sev,
                "title": clean_title,
                "detail": clean_detail,
                "amt": amt,
                "docs": json.dumps(docs, ensure_ascii=False),
            },
        )
        .mappings()
        .one()
    )

    sig_id = int(row["signal_id"])
    new_status = str(row["status"])
    prev_status = str(prev["status"]) if prev is not None else None
    was_reopened = prev_status in ("closed", "suppressed") and new_status == "open"
    disclosure: str | None = None
    if prev_status in ("closed", "suppressed") and new_status == prev_status:
        disclosure = (
            f"信号 #{sig_id}（{s_code}/{d_key}）原状态为 {prev_status}，本次重复检出未自动重开"
        )
    elif was_reopened and is_sf:
        disclosure = (
            f"资金安全带信号 #{sig_id}（{s_code}）再次检出异常，已从 {prev_status} 强制重开"
        )

    return SignalUpsertResult(
        signal_id=sig_id,
        status=new_status,
        was_reopened=was_reopened,
        disclosure=disclosure,
    )


def suppress_signal_event(
    session: Session,
    tenant_id: str,
    *,
    signal_id: int,
    suppressed_until: datetime,
) -> None:
    """对非资金安全带信号设置带到期时间的临时抑制；资金安全带（sf_*）严禁抑制。"""
    t_id, s_role, _user = _require_rls_session_context(session, tenant_id)
    if s_role not in ("boss", "finance", "ops", "admin"):
        raise PermissionError(f"角色 {s_role!r} 无权抑制信号")
    if not isinstance(suppressed_until, datetime):
        raise ValueError("suppressed_until 必须为 datetime")
    row = (
        session.execute(
            text(
                "SELECT signal_code FROM sig_signal_events"
                " WHERE tenant_id = :t AND signal_id = :sid FOR UPDATE"
            ),
            {"t": t_id, "sid": signal_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise LookupError(f"信号 {signal_id} 不存在或当前权限不可见")
    if str(row["signal_code"]) in SAFETY_FLOOR_SIGNAL_CODES:
        raise ValueError("6 项资金安全带信号不可抑制，必须响应处置")
    session.execute(
        text(
            "UPDATE sig_signal_events"
            " SET status = 'suppressed', suppressed_until = :until, updated_at = now()"
            " WHERE tenant_id = :t AND signal_id = :sid"
        ),
        {"t": t_id, "sid": signal_id, "until": suppressed_until},
    )


def _row_to_action(row: Mapping[Any, Any]) -> ActionRecord:
    ev = row["verification_evidence"]
    ev_dict = dict(ev) if isinstance(ev, Mapping) else {}
    return ActionRecord(
        action_id=int(row["action_id"]),
        tenant_id=str(row["tenant_id"]),
        signal_id=int(row["signal_id"]),
        card_id=str(row["card_id"]),
        selected_option=str(row["selected_option"]),
        owner_role=str(row["owner_role"]),
        owner_user_id=str(row["owner_user_id"]),
        billing_customer_id=(
            int(row["billing_customer_id"]) if row["billing_customer_id"] is not None else None
        ),
        status=str(row["status"]),
        verification_level=str(row["verification_level"]),
        verification_evidence=ev_dict,
        due_date=row["due_date"],
        closed_at=row["closed_at"],
        closed_by=str(row["closed_by"]) if row["closed_by"] is not None else None,
        decision_title=(
            str(row["decision_title"]) if row.get("decision_title") is not None else None
        ),
        decision_detail=(
            str(row["decision_detail"]) if row.get("decision_detail") is not None else None
        ),
        source_ref=str(row["source_ref"]) if row.get("source_ref") is not None else None,
        idempotency_key=(
            str(row["idempotency_key"]) if row.get("idempotency_key") is not None else None
        ),
    )


def create_action_from_signal(
    session: Session,
    tenant_id: str,
    *,
    signal_id: int,
    card_id: str,
    selected_option: str,
    owner_user_id: str,
    due_date: date,
    as_of_date: date,
    library: StrategyCardLibrary | None = None,
    unlocked_capability_bits: Iterable[str] | None = None,
    owner_role_override: str | None = None,
    billing_customer_id: int | None = None,
    decision_title: str | None = None,
    decision_detail: str | None = None,
    source_ref: str | None = None,
    idempotency_key: str | None = None,
) -> ActionRecord:
    """将信号按合法策略卡实例化为行动记录（行锁信号防并发竞态，sales 走受控 SECURITY DEFINER）。"""
    t_id, s_role, s_user = _require_rls_session_context(session, tenant_id)
    if isinstance(signal_id, bool) or not isinstance(signal_id, int) or signal_id <= 0:
        raise ValueError("signal_id 必须为正整数")
    cid = _require_non_empty_str(card_id, "card_id")
    opt = _require_non_empty_str(selected_option, "selected_option")
    uid = _require_non_empty_str(owner_user_id, "owner_user_id")
    if not isinstance(due_date, date) or isinstance(due_date, datetime):
        raise ValueError("due_date 必须为 date")
    if due_date < as_of_date:
        raise ValueError("due_date 不能早于当前日期 as_of_date")
    bc_override = _require_optional_int(billing_customer_id, "billing_customer_id")

    lib = library if library is not None else load_strategy_cards()
    card = lib.get(cid)
    if card is None:
        raise ValueError(f"未注册策略卡: {cid!r}")
    if card.is_expired(as_of_date):
        raise ValueError(
            f"策略卡 {card.card_id} 已于 {card.review_by_date.isoformat()} 过复核期，禁止新建行动"
        )
    if opt not in card.option_ids():
        raise ValueError(
            f"动作选项 {opt!r} 不在策略卡 {card.card_id} 候选集 {sorted(card.option_ids())} 中"
        )

    override_role = (
        owner_role_override.strip()
        if isinstance(owner_role_override, str) and owner_role_override.strip()
        else None
    )
    owner_role = override_role or card.decision_owner_role
    if owner_role not in VALID_OWNER_ROLES:
        raise ValueError(f"非法 owner_role: {owner_role!r}")
    if (
        override_role is not None
        and s_role not in ("boss", "admin")
        and override_role != card.decision_owner_role
    ):
        raise PermissionError(
            f"当前角色 {s_role!r} 不得将策略卡 {card.card_id} 责任角色 "
            f"{card.decision_owner_role!r} 改写为 {override_role!r}"
        )
    if s_role == "finance" and owner_role == "sales":
        raise PermissionError(
            "财务岗位不可向业务员派发行动单，请交老板或业务主管统筹分派"
        )

    if s_role == "sales":
        if owner_role != "sales" or uid != s_user:
            raise PermissionError("业务员仅可为本人创建 sales 责任行动")
        sig_query = (
            "SELECT signal_id, signal_code, billing_customer_id, status,"
            "       entity_type, entity_id"
            " FROM sig_signal_events"
            " WHERE tenant_id = :t AND signal_id = :sid"
        )
    else:
        sig_query = (
            "SELECT signal_id, signal_code, billing_customer_id, status,"
            "       entity_type, entity_id"
            " FROM sig_signal_events"
            " WHERE tenant_id = :t AND signal_id = :sid FOR UPDATE"
        )

    sig_row = (
        session.execute(text(sig_query), {"t": t_id, "sid": signal_id}).mappings().first()
    )
    if sig_row is None:
        raise LookupError(f"信号 {signal_id} 不存在或当前权限不可见")
    sig_code = str(sig_row["signal_code"])
    if sig_code != card.trigger_signal_ref:
        raise ValueError(
            f"策略卡 {card.card_id} 仅匹配信号 {card.trigger_signal_ref!r}，"
            f"不能挂接到 {sig_code!r}"
        )
    if str(sig_row["status"]) in ("closed", "suppressed"):
        raise ValueError(f"信号 {signal_id} 当前状态为 {sig_row['status']}，禁止新建行动")

    if sig_code not in SAFETY_FLOOR_SIGNAL_CODES:
        unlocked = expand_capability_bits(unlocked_capability_bits)
        missing = [b for b in card.required_capability_bits if b not in unlocked]
        if missing:
            raise ValueError(
                f"策略卡 {card.card_id} 缺少能力位 {missing}，按只降不升原则拒绝启用"
            )

    sig_bc = (
        int(sig_row["billing_customer_id"])
        if sig_row["billing_customer_id"] is not None
        else None
    )
    sig_etype = str(sig_row["entity_type"]) if sig_row["entity_type"] is not None else None
    sig_eid = str(sig_row["entity_id"]) if sig_row["entity_id"] is not None else None
    if sig_bc is not None and bc_override is not None and int(bc_override) != sig_bc:
        raise ValueError("行动绑定客户与信号归属客户不一致，禁止跨店覆盖")
    if sig_bc is None and sig_etype != "customer" and bc_override is not None:
        if sig_etype == "product":
            raise ValueError("产品级信号缺少结算主体，禁止用 billing_customer_id 覆盖绑定客户")
        raise ValueError(
            f"非客户级信号（{sig_etype or 'unknown'}）缺少结算主体，"
            "禁止用 billing_customer_id 覆盖绑定客户"
        )
    if sig_bc is None and sig_etype == "customer" and bc_override is not None:
        if sig_eid is None or not sig_eid.strip().isdigit():
            raise ValueError("客户级信号标识非纯数字客户 ID，禁止用 billing_customer_id 覆盖绑定")
        if int(bc_override) != int(sig_eid.strip()):
            raise ValueError("行动绑定客户与信号归属客户不一致，禁止跨店覆盖")
    final_bc = bc_override if bc_override is not None else sig_bc

    if s_role == "sales":
        new_id = session.execute(
            text(
                "SELECT fn_sales_create_own_action("
                " :t, :sid, :cid, :opt, :vlevel, :due, :bc)"
            ),
            {
                "t": t_id,
                "sid": signal_id,
                "cid": card.card_id,
                "opt": opt,
                "vlevel": card.verification_level,
                "due": due_date,
                "bc": final_bc,
            },
        ).scalar()
        row = (
            session.execute(
                text(
                    "SELECT action_id, tenant_id, signal_id, card_id, selected_option,"
                    "       owner_role, owner_user_id, billing_customer_id,"
                    "       status, verification_level, verification_evidence,"
                    "       due_date, closed_at, closed_by,"
                    "       decision_title, decision_detail, source_ref, idempotency_key"
                    " FROM act_action_records"
                    " WHERE tenant_id = :t AND action_id = :aid"
                ),
                {"t": t_id, "aid": int(new_id or 0)},
            )
            .mappings()
            .one()
        )
        return _row_to_action(row)

    clean_dtitle = (
        decision_title.strip()
        if isinstance(decision_title, str) and decision_title.strip()
        else None
    )
    clean_ddetail = (
        decision_detail.strip()
        if isinstance(decision_detail, str) and decision_detail.strip()
        else None
    )
    clean_sref = (
        source_ref.strip() if isinstance(source_ref, str) and source_ref.strip() else None
    )
    clean_idem = (
        idempotency_key.strip()
        if isinstance(idempotency_key, str) and idempotency_key.strip()
        else None
    )

    row = (
        session.execute(
            text(
                """
INSERT INTO act_action_records (
    tenant_id, signal_id, card_id, selected_option,
    owner_role, owner_user_id, billing_customer_id,
    status, verification_level, due_date,
    decision_title, decision_detail, source_ref, idempotency_key
) VALUES (
    :t, :sid, :cid, :opt,
    :role, :uid, :bc,
    'open', :vlevel, :due,
    :dtitle, :ddetail, :sref, :idem
)
RETURNING action_id, tenant_id, signal_id, card_id, selected_option,
          owner_role, owner_user_id, billing_customer_id,
          status, verification_level, verification_evidence,
          due_date, closed_at, closed_by,
          decision_title, decision_detail, source_ref, idempotency_key
"""
            ),
            {
                "t": t_id,
                "sid": signal_id,
                "cid": card.card_id,
                "opt": opt,
                "role": owner_role,
                "uid": uid,
                "bc": final_bc,
                "vlevel": card.verification_level,
                "due": due_date,
                "dtitle": clean_dtitle,
                "ddetail": clean_ddetail,
                "sref": clean_sref,
                "idem": clean_idem,
            },
        )
        .mappings()
        .one()
    )
    return _row_to_action(row)


def create_or_reuse_action_from_signal(
    session: Session,
    tenant_id: str,
    *,
    signal_id: int,
    card_id: str,
    selected_option: str,
    owner_user_id: str,
    due_date: date,
    as_of_date: date,
    library: StrategyCardLibrary | None = None,
    unlocked_capability_bits: Iterable[str] | None = None,
    owner_role_override: str | None = None,
    billing_customer_id: int | None = None,
    decision_title: str | None = None,
    decision_detail: str | None = None,
    source_ref: str | None = None,
    idempotency_key: str | None = None,
) -> tuple[ActionRecord, bool]:
    """按幂等键复用已有活动行动，无活动行动时新建；返回 (record, reused)。"""
    t_id, _s_role, _s_user = _require_rls_session_context(session, tenant_id)
    clean_idem = (
        idempotency_key.strip()
        if isinstance(idempotency_key, str) and idempotency_key.strip()
        else None
    )

    def _find_active() -> ActionRecord | None:
        if clean_idem is None:
            return None
        existing = (
            session.execute(
                text(
                    "SELECT action_id, tenant_id, signal_id, card_id, selected_option,"
                    "       owner_role, owner_user_id, billing_customer_id,"
                    "       status, verification_level, verification_evidence,"
                    "       due_date, closed_at, closed_by,"
                    "       decision_title, decision_detail, source_ref, idempotency_key"
                    " FROM act_action_records"
                    " WHERE tenant_id = :t"
                    "   AND idempotency_key = :ik"
                    "   AND status IN ('open', 'in_progress')"
                    " ORDER BY action_id ASC LIMIT 1"
                ),
                {"t": t_id, "ik": clean_idem},
            )
            .mappings()
            .first()
        )
        return _row_to_action(existing) if existing is not None else None

    found = _find_active()
    if found is not None:
        return found, True

    try:
        with session.begin_nested():
            created = create_action_from_signal(
                session,
                t_id,
                signal_id=signal_id,
                card_id=card_id,
                selected_option=selected_option,
                owner_user_id=owner_user_id,
                due_date=due_date,
                as_of_date=as_of_date,
                library=library,
                unlocked_capability_bits=unlocked_capability_bits,
                owner_role_override=owner_role_override,
                billing_customer_id=billing_customer_id,
                decision_title=decision_title,
                decision_detail=decision_detail,
                source_ref=source_ref,
                idempotency_key=clean_idem,
            )
            return created, False
    except IntegrityError:
        found_after_race = _find_active()
        if found_after_race is not None:
            return found_after_race, True
        raise


def validate_verification_evidence(
    verification_level: str,
    evidence: Mapping[str, Any],
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """按三级核验契约白名单校验并重建凭据字典（彻底丢弃多余伪造键）。"""
    if not isinstance(evidence, Mapping):
        raise ValueError("verification_evidence 必须为对象映射")

    if verification_level == "A_direct_erp_doc":
        raw_docs = evidence.get("erp_doc_nos")
        if not isinstance(raw_docs, list) or not raw_docs or any(
            not isinstance(d, str) or not d.strip() for d in raw_docs
        ):
            raise ValueError("A_direct_erp_doc 必须提供非空 erp_doc_nos 原单号列表")
        doc_type = _require_non_empty_str(evidence.get("doc_type"), "doc_type")
        if doc_type not in LEVEL_A_DOC_TABLES:
            raise ValueError(
                f"doc_type={doc_type!r} 未注册，须属于 {sorted(LEVEL_A_DOC_TABLES)}"
            )
        verified_str, verified_dt = _parse_verified_at_date(evidence.get("verified_at"))
        if as_of_date is not None:
            min_dt = as_of_date - timedelta(days=LEVEL_A_VERIFY_MAX_AGE_DAYS)
            if verified_dt > as_of_date or verified_dt < min_dt:
                raise ValueError(
                    f"verified_at={verified_dt.isoformat()} 超出有效核验窗 "
                    f"[{min_dt.isoformat()}, {as_of_date.isoformat()}]"
                )
        return {
            "erp_doc_nos": [d.strip() for d in raw_docs],
            "doc_type": doc_type,
            "verified_at": verified_str,
            "confidence_tier": "level_a_erp_verified",
        }

    if verification_level == "B_indirect_observation":
        metric_key = _require_non_empty_str(evidence.get("metric_key"), "metric_key")
        if metric_key not in LEVEL_B_METRICS:
            raise ValueError(
                f"metric_key={metric_key!r} 未注册，须属于 {sorted(LEVEL_B_METRICS)}"
            )
        win = evidence.get("observation_window_days")
        if isinstance(win, bool) or not isinstance(win, int) or not (1 <= win <= 90):
            raise ValueError("B_indirect_observation 必须提供 1..90 的整数 observation_window_days")
        out: dict[str, Any] = {
            "metric_key": metric_key,
            "observation_window_days": win,
            "confidence_tier": "level_b_indirect_observation",
        }
        if "baseline_value" in evidence:
            out["baseline_value"] = _require_finite_number(
                evidence["baseline_value"], "baseline_value"
            )
        if "observed_value" in evidence:
            out["observed_value"] = _require_finite_number(
                evidence["observed_value"], "observed_value"
            )
        return out

    if verification_level == "C_owner_report":
        summary = _require_non_empty_str(evidence.get("report_summary"), "report_summary")
        if len(summary) < 4:
            raise ValueError("C_owner_report 的 report_summary 至少 4 个字符")
        reported_by = _require_non_empty_str(evidence.get("reported_by"), "reported_by")
        return {
            "report_summary": summary,
            "reported_by": reported_by,
            "confidence_tier": "level_c_self_reported_unverified_by_erp",
        }

    raise ValueError(f"未知 verification_level: {verification_level!r}")


def _resolve_action_billing_customer_id(
    billing_customer_id: int | None,
    entity_type: str | None,
    entity_id: str | None,
    *,
    signal_billing_customer_id: int | None = None,
) -> int | None:
    """与 0039 数据库函数一致：严格以信号归属结算主体为准，禁止非客户信号借行动字段跨店劫持。"""
    if signal_billing_customer_id is not None:
        return int(signal_billing_customer_id)
    if entity_type == "customer" and isinstance(entity_id, str) and entity_id.strip().isdigit():
        return int(entity_id.strip())
    if entity_type is not None:
        return None
    return billing_customer_id


def _verify_level_a_docs_in_db(
    session: Session,
    tenant_id: str,
    doc_type: str,
    doc_nos: list[str],
    *,
    as_of_date: date,
    billing_customer_id: int | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    action_created_at: datetime | None = None,
    signal_code: str | None = None,
    signal_billing_customer_id: int | None = None,
    server_today: date | None = None,
) -> dict[str, Any]:
    """核验 ERP 单据存在、已确认未红冲且绑定目标实体（Fable P0-4 / P-01）。"""
    allowed_for_signal = _LEVEL_A_ALLOWED_DOC_TYPES_BY_SIGNAL.get(signal_code or "")
    if allowed_for_signal is not None and doc_type not in allowed_for_signal:
        raise ValueError(
            f"A 级核验失败：信号 {signal_code} 不接受单据类型 {doc_type!r}，"
            f"允许：{sorted(allowed_for_signal)}"
        )
    table_name, col_name = LEVEL_A_DOC_TABLES[doc_type]
    min_dt = as_of_date - timedelta(days=LEVEL_A_VERIFY_MAX_AGE_DAYS)
    if server_today is not None:
        min_dt = max(
            min_dt, server_today - timedelta(days=LEVEL_A_VERIFY_MAX_AGE_DAYS)
        )
    if doc_type != "policy" and action_created_at is not None:
        created_sh = (
            action_created_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
            if action_created_at.tzinfo is not None
            else action_created_at.date()
        )
        if created_sh <= as_of_date:
            min_dt = max(min_dt, created_sh)
    eff_bc = _resolve_action_billing_customer_id(
        billing_customer_id,
        entity_type,
        entity_id,
        signal_billing_customer_id=signal_billing_customer_id,
    )
    sku_scope = (
        entity_id.strip()
        if eff_bc is None and entity_type == "product" and isinstance(entity_id, str)
        and entity_id.strip()
        else None
    )
    params: dict[str, Any] = {
        "t": tenant_id,
        "docs": doc_nos,
        "min_dt": min_dt,
        "max_dt": as_of_date,
    }
    if eff_bc is not None:
        params["bc"] = eff_bc
    if sku_scope is not None:
        params["sku_scope"] = sku_scope

    if doc_type == "policy":
        policy_end_clause = (
            " AND (valid_to IS NULL OR valid_to >= :max_dt)"
            if signal_code == "sf_05"
            else " AND (valid_to IS NULL OR valid_to >= :min_dt)"
        )
        stmt = (
            f"SELECT {col_name} FROM {table_name}"
            f" WHERE tenant_id = :t AND {col_name} = ANY(:docs)"
            "   AND (valid_from IS NULL OR valid_from <= :max_dt)"
            f"{policy_end_clause}"
        )
    elif doc_type == "sales_order":
        cust_bind = (
            " AND (o.billing_customer_id = :bc OR o.delivery_store_id = :bc"
            "      OR EXISTS (SELECT 1 FROM public.std_customers c"
            "                 WHERE c.tenant_id = :t"
            "                   AND c.customer_id = COALESCE(o.delivery_store_id,"
            "                                                o.billing_customer_id)"
            "                   AND COALESCE(c.billing_customer_id, c.customer_id) = :bc))"
            if eff_bc is not None
            else ""
        )
        sku_bind = (
            " AND EXISTS (SELECT 1 FROM public.std_sales_order_lines sl"
            "             JOIN public.std_products sp"
            "               ON sp.tenant_id = :t AND sp.product_id = sl.product_id"
            "            WHERE sl.tenant_id = :t AND sl.order_id = o.order_id"
            "              AND sp.sku = :sku_scope)"
            if sku_scope is not None
            else ""
        )
        rev_clause = (
            "   AND COALESCE(o.is_reversal, FALSE) = TRUE"
            if signal_code == "sf_05"
            else (
                "   AND COALESCE(o.is_reversal, FALSE) = FALSE"
                "   AND NOT EXISTS ("
                "       SELECT 1 FROM public.std_sales_orders rv"
                "        WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE"
                "          AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id"
                "   )"
            )
        )
        stmt = (
            "SELECT o.doc_no FROM public.std_sales_orders o"
            " WHERE o.tenant_id = :t AND o.doc_no = ANY(:docs)"
            "   AND o.order_status = 'confirmed'"
            f"{rev_clause}"
            "   AND o.business_date BETWEEN :min_dt AND :max_dt"
            f"{cust_bind}{sku_bind}"
        )
    elif doc_type == "payment":
        cust_bind = (
            " AND (p.customer_id = :bc"
            "      OR EXISTS (SELECT 1 FROM public.std_customers c"
            "                 WHERE c.tenant_id = :t AND c.customer_id = p.customer_id"
            "                   AND COALESCE(c.billing_customer_id, c.customer_id) = :bc))"
            if eff_bc is not None
            else ""
        )
        stmt = (
            "SELECT p.doc_no FROM public.std_payments p"
            " WHERE p.tenant_id = :t AND p.doc_no = ANY(:docs)"
            "   AND p.business_date BETWEEN :min_dt AND :max_dt"
            f"{cust_bind}"
        )
    elif doc_type == "return_order":
        cust_bind = (
            " AND (r.customer_id = :bc"
            "      OR EXISTS (SELECT 1 FROM public.std_customers c"
            "                 WHERE c.tenant_id = :t AND c.customer_id = r.customer_id"
            "                   AND COALESCE(c.billing_customer_id, c.customer_id) = :bc))"
            if eff_bc is not None
            else ""
        )
        stmt = (
            "SELECT r.doc_no FROM public.std_returns r"
            " WHERE r.tenant_id = :t AND r.doc_no = ANY(:docs)"
            "   AND r.return_status = 'confirmed'"
            "   AND COALESCE(r.is_reversal, FALSE) = FALSE"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM public.std_returns rrv"
            "        WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE"
            "          AND rrv.return_status = 'confirmed'"
            "          AND rrv.original_doc_id = r.return_id"
            "   )"
            "   AND r.business_date BETWEEN :min_dt AND :max_dt"
            f"{cust_bind}"
        )
    elif doc_type == "delivery":
        cust_bind = (
            " AND EXISTS (SELECT 1 FROM public.std_sales_orders o"
            "             WHERE o.tenant_id = :t AND o.order_id = d.sales_order_id"
            "               AND (o.billing_customer_id = :bc OR o.delivery_store_id = :bc"
            "                    OR EXISTS (SELECT 1 FROM public.std_customers c"
            "                               WHERE c.tenant_id = :t"
            "                                 AND c.customer_id = COALESCE("
            "                                     o.delivery_store_id, o.billing_customer_id)"
            "                                 AND COALESCE(c.billing_customer_id, c.customer_id)"
            "                                     = :bc)))"
            if eff_bc is not None
            else ""
        )
        sku_bind = (
            " AND EXISTS (SELECT 1 FROM public.std_delivery_lines dl"
            "             JOIN public.std_products sp"
            "               ON sp.tenant_id = :t AND sp.product_id = dl.product_id"
            "            WHERE dl.tenant_id = :t AND dl.delivery_id = d.delivery_id"
            "              AND sp.sku = :sku_scope)"
            if sku_scope is not None
            else ""
        )
        stmt = (
            "SELECT d.doc_no FROM public.std_deliveries d"
            " WHERE d.tenant_id = :t AND d.doc_no = ANY(:docs)"
            "   AND COALESCE(d.is_reversal, FALSE) = FALSE"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM public.std_deliveries drv"
            "        WHERE drv.tenant_id = d.tenant_id AND drv.is_reversal = TRUE"
            "          AND drv.original_doc_id = d.delivery_id"
            "   )"
            "   AND d.business_date BETWEEN :min_dt AND :max_dt"
            f"{cust_bind}{sku_bind}"
        )
    elif doc_type == "stock_count":
        sku_bind = " AND scl.sku = :sku_scope" if sku_scope is not None else ""
        stmt = (
            "SELECT sc.doc_no FROM public.std_stock_counts sc"
            " WHERE sc.tenant_id = :t AND sc.doc_no = ANY(:docs)"
            "   AND sc.business_date BETWEEN :min_dt AND :max_dt"
            "   AND EXISTS ("
            "       SELECT 1 FROM public.std_stock_count_lines scl"
            "        WHERE scl.tenant_id = sc.tenant_id"
            "          AND scl.doc_no = sc.doc_no"
            "          AND scl.counted_qty >= 0"
            f"{sku_bind}"
            "   )"
        )
    elif doc_type == "inventory_move":
        move_min_dt = min_dt
        if action_created_at is not None:
            created_sh = (
                action_created_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
                if action_created_at.tzinfo is not None
                else action_created_at.date()
            )
            if created_sh <= as_of_date:
                move_min_dt = max(min_dt, created_sh)
        params["move_min_dt"] = move_min_dt
        sku_bind = " AND m.sku = :sku_scope" if sku_scope is not None else ""
        stmt = (
            "SELECT m.doc_no FROM public.std_inventory_moves m"
            " WHERE m.tenant_id = :t AND m.doc_no = ANY(:docs)"
            "   AND m.business_date BETWEEN :move_min_dt AND :max_dt"
            f"{sku_bind}"
        )
    else:
        po_min_dt = min_dt
        if action_created_at is not None:
            created_sh = (
                action_created_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
                if action_created_at.tzinfo is not None
                else action_created_at.date()
            )
            if created_sh <= as_of_date:
                po_min_dt = max(min_dt, created_sh)
        params["po_min_dt"] = po_min_dt
        po_sku_clause = ""
        if entity_type == "product" and isinstance(entity_id, str) and entity_id.strip():
            params["po_sku"] = entity_id.strip()
            po_sku_clause = (
                " AND EXISTS ("
                "     SELECT 1 FROM public.std_purchase_order_lines pol"
                "     JOIN public.std_products sp"
                "       ON sp.product_id = pol.product_id AND sp.tenant_id = :t"
                "    WHERE pol.po_id = po.po_id AND pol.tenant_id = :t"
                "      AND sp.sku = :po_sku"
                " )"
            )
        stmt = (
            f"SELECT {col_name} FROM {table_name} po"
            f" WHERE po.tenant_id = :t AND po.{col_name} = ANY(:docs)"
            "   AND po.po_status = 'confirmed'"
            "   AND COALESCE(po.is_reversal, FALSE) = FALSE"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM public.std_purchase_orders prv"
            "        WHERE prv.tenant_id = po.tenant_id AND prv.is_reversal = TRUE"
            "          AND prv.po_status = 'confirmed'"
            "          AND prv.original_doc_id = po.po_id"
            "   )"
            "   AND po.business_date BETWEEN :po_min_dt AND :max_dt"
            f"{po_sku_clause}"
        )
    found = set(session.scalars(text(stmt), params).all())
    missing = [d for d in doc_nos if d not in found]
    if missing:
        scope_hint = f"（绑定结算主体 #{eff_bc}）" if eff_bc is not None else ""
        raise ValueError(
            f"A 级核验失败：单据表 {table_name} 在有效业务日期窗 "
            f"[{min_dt.isoformat()}, {as_of_date.isoformat()}] 内{scope_hint}"
            f"未核实到已确认有效单号 {missing}，拒绝签发 level_a_erp_verified"
        )
    return {
        "doc_type": doc_type,
        "bound_billing_customer_id": eff_bc,
        "verified_count": len(found),
    }


def _compute_level_b_metric_from_db(
    session: Session,
    tenant_id: str,
    *,
    metric_key: str,
    window_days: int,
    as_of_date: date,
    billing_customer_id: int | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    signal_billing_customer_id: int | None = None,
) -> tuple[float, float, dict[str, Any]]:
    """按行动归属实体范围由服务端从真实经营表重算基期与观测期指标（含退货/同窗红冲净额）。"""
    obs_start = as_of_date - timedelta(days=window_days - 1)
    obs_end = as_of_date
    base_end = obs_start - timedelta(days=1)
    base_start = base_end - timedelta(days=window_days - 1)

    eff_bc = _resolve_action_billing_customer_id(
        billing_customer_id,
        entity_type,
        entity_id,
        signal_billing_customer_id=signal_billing_customer_id,
    )
    extra_params: dict[str, Any] = {}
    scope_meta: dict[str, Any] = {"scope": "tenant"}
    cust_clause = ""
    ret_cust_clause = ""
    sku_clause = ""

    if eff_bc is not None:
        extra_params["bc"] = eff_bc
        scope_meta = {"scope": "billing_customer", "billing_customer_id": eff_bc}
        cust_clause = (
            " AND (o.billing_customer_id = :bc OR o.delivery_store_id = :bc"
            "      OR EXISTS (SELECT 1 FROM public.std_customers c"
            "                 WHERE c.tenant_id = :t"
            "                   AND c.customer_id = COALESCE(o.delivery_store_id,"
            "                                                o.billing_customer_id)"
            "                   AND COALESCE(c.billing_customer_id, c.customer_id) = :bc))"
        )
        ret_cust_clause = (
            " AND (r.customer_id = :bc"
            "      OR EXISTS (SELECT 1 FROM public.std_customers c"
            "                 WHERE c.tenant_id = :t AND c.customer_id = r.customer_id"
            "                   AND COALESCE(c.billing_customer_id, c.customer_id) = :bc))"
        )
    elif entity_type == "product" and entity_id:
        extra_params["sku"] = entity_id
        scope_meta = {"scope": "product", "sku": entity_id}
        sku_clause = (
            " AND EXISTS (SELECT 1 FROM public.std_sales_order_lines sl"
            "             JOIN public.std_products sp ON sp.product_id = sl.product_id"
            "            WHERE sl.order_id = o.order_id AND sp.tenant_id = :t"
            "              AND sp.sku = :sku)"
        )
    elif entity_type in ("customer", "product"):
        # Fail-closed：客户/商品维度信号若缺失实体主键，严禁静默扩大到全租户（Fable P1-4）
        raise ValueError(
            f"B 级观测拒绝降级到全租户口径：entity_type={entity_type!r} 缺少可绑定实体标识"
        )

    confirmed_order_filter = (
        " WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
        "   AND COALESCE(o.is_reversal, FALSE) = FALSE"
        "   AND o.business_date BETWEEN :d1 AND :d2"
        "   AND NOT EXISTS ("
        "       SELECT 1 FROM public.std_sales_orders rv"
        "        WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE"
        "          AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id"
        "          AND rv.business_date BETWEEN :d1 AND :d2"
        "   )"
    )
    active_return_filter = (
        " WHERE r.tenant_id = :t AND r.return_status = 'confirmed'"
        "   AND COALESCE(r.is_reversal, FALSE) = FALSE"
        "   AND r.business_date BETWEEN :d1 AND :d2"
        "   AND NOT EXISTS ("
        "       SELECT 1 FROM public.std_returns rrv"
        "        WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE"
        "          AND rrv.return_status = 'confirmed'"
        "          AND rrv.original_doc_id = r.return_id"
        "          AND rrv.business_date BETWEEN :d1 AND :d2"
        "   )"
    )

    if metric_key == "active_store_count":
        stmt = (
            "SELECT COUNT(DISTINCT COALESCE(o.delivery_store_id, o.billing_customer_id))"
            " FROM public.std_sales_orders o"
            f"{confirmed_order_filter}{cust_clause}{sku_clause}"
        )
    elif metric_key == "order_count":
        stmt = (
            "SELECT COUNT(*) FROM public.std_sales_orders o"
            f"{confirmed_order_filter}{cust_clause}{sku_clause}"
        )
    elif metric_key == "return_count":
        ret_sku = (
            " AND EXISTS (SELECT 1 FROM public.std_return_lines rl"
            "             JOIN public.std_products sp ON sp.product_id = rl.product_id"
            "            WHERE rl.return_id = r.return_id AND sp.tenant_id = :t"
            "              AND sp.sku = :sku)"
            if "sku" in extra_params
            else ""
        )
        stmt = (
            "SELECT COUNT(*) FROM public.std_returns r"
            f"{active_return_filter}{ret_cust_clause}{ret_sku}"
        )
    elif metric_key == "net_sales_cents":
        stmt = "SELECT public.fn_action_net_sales(:t, :d1, :d2, :bc, :sku)"
        extra_params = {"bc": eff_bc, "sku": extra_params.get("sku")}
    else:
        raise ValueError(f"不支持的观测指标: {metric_key!r}")

    base_val, obs_val = (
        session.scalar(text(stmt), {"t": tenant_id, "d1": d1, "d2": d2, **extra_params})
        for d1, d2 in ((base_start, base_end), (obs_start, obs_end))
    )
    if base_val is None or obs_val is None:
        raise ValueError("B 级核验发现未拆明细退货，无法确定实际净销，请先核对退货。")
    base_val, obs_val = int(base_val), int(obs_val)
    return base_val, obs_val, scope_meta


def transition_action_status(
    session: Session,
    tenant_id: str,
    *,
    action_id: int,
    new_status: str,
    actor_user_id: str,
    reason: str | None = None,
    as_of_date: date | None = None,
) -> ActionRecord:
    """推进非核验关闭态（in_progress / rejected / expired）；严格按角色与截止日拦截自决终态。"""
    t_id, s_role, s_user = _require_rls_session_context(
        session, tenant_id, expected_user_id=_require_non_empty_str(actor_user_id, "actor_user_id")
    )
    if isinstance(action_id, bool) or not isinstance(action_id, int) or action_id <= 0:
        raise ValueError("action_id 必须为正整数")
    if new_status == "verified_closed":
        raise ValueError("核验关闭必须调用 verify_and_close_action 并提交分级凭据")
    if new_status not in ("in_progress", "rejected", "expired"):
        raise ValueError(f"非法目标状态: {new_status!r}")

    if new_status == "expired":
        if s_role not in ("boss", "finance", "admin"):
            raise PermissionError(f"角色 {s_role!r} 无权将行动置为 expired")
        if as_of_date is None:
            raise ValueError("置为 expired 必须传入 as_of_date 并校验已过截止日")
    if new_status == "rejected":
        if s_role == "sales":
            raise PermissionError("业务员不可自行否决名下行动，须交主管/财务处理")
        if not isinstance(reason, str) or len(reason.strip()) < 4:
            raise ValueError("置为 rejected 必须提供至少 4 个字符的 reason")

    if s_role == "sales":
        cur = (
            session.execute(
                text(
                    "SELECT status, due_date, verification_evidence FROM act_action_records"
                    " WHERE tenant_id = :t AND action_id = :aid"
                ),
                {"t": t_id, "aid": action_id},
            )
            .mappings()
            .first()
        )
    else:
        cur = (
            session.execute(
                text(
                    "SELECT status, due_date, verification_evidence FROM act_action_records"
                    " WHERE tenant_id = :t AND action_id = :aid FOR UPDATE"
                ),
                {"t": t_id, "aid": action_id},
            )
            .mappings()
            .first()
        )
    if cur is None:
        raise LookupError(f"行动 {action_id} 不存在或当前权限不可见")
    cur_status = str(cur["status"])
    if cur_status in TERMINAL_ACTION_STATUSES:
        raise ValueError(f"行动 {action_id} 已处于终态 {cur_status}，禁止篡改状态")
    if cur_status == "in_progress" and new_status == "in_progress":
        raise ValueError(f"行动 {action_id} 已处于 in_progress")
    if new_status == "expired" and as_of_date is not None and as_of_date <= cur["due_date"]:
        raise ValueError(
            f"行动 {action_id} 截止日为 {cur['due_date'].isoformat()}，尚未到期不可置为 expired"
        )

    raw_ev = cur["verification_evidence"]
    ev = dict(raw_ev) if isinstance(raw_ev, Mapping) else {}
    if reason and reason.strip():
        ev["transition_reason"] = reason.strip()

    if s_role == "sales":
        session.execute(
            text("SELECT fn_sales_update_own_action(:t, :aid, :st, CAST(:ev AS jsonb))"),
            {
                "t": t_id,
                "aid": action_id,
                "st": new_status,
                "ev": json.dumps(ev, ensure_ascii=False),
            },
        )
        row = (
            session.execute(
                text(
                    "SELECT action_id, tenant_id, signal_id, card_id, selected_option,"
                    "       owner_role, owner_user_id, billing_customer_id,"
                    "       status, verification_level, verification_evidence,"
                    "       due_date, closed_at, closed_by"
                    " FROM act_action_records"
                    " WHERE tenant_id = :t AND action_id = :aid"
                ),
                {"t": t_id, "aid": action_id},
            )
            .mappings()
            .one()
        )
        return _row_to_action(row)

    is_terminal = new_status in ("rejected", "expired")
    closed_ts = (
        datetime.combine(as_of_date, datetime.min.time(), tzinfo=timezone.utc)
        if new_status == "expired" and as_of_date is not None
        else None
    )
    row = (
        session.execute(
            text(
                """
UPDATE act_action_records
SET status = :st,
    verification_evidence = CAST(:ev AS jsonb),
    closed_at = CASE
        WHEN :st = 'expired' THEN COALESCE(:closed_ts, now())
        WHEN :term THEN now()
        ELSE closed_at
    END,
    closed_by = CASE WHEN :term THEN :actor ELSE closed_by END,
    updated_at = now()
WHERE tenant_id = :t AND action_id = :aid
RETURNING action_id, tenant_id, signal_id, card_id, selected_option,
          owner_role, owner_user_id, billing_customer_id,
          status, verification_level, verification_evidence,
          due_date, closed_at, closed_by
"""
            ),
            {
                "t": t_id,
                "aid": action_id,
                "st": new_status,
                "ev": json.dumps(ev, ensure_ascii=False),
                "term": is_terminal,
                "closed_ts": closed_ts,
                "actor": s_user,
            },
        )
        .mappings()
        .one()
    )
    return _row_to_action(row)


def verify_and_close_action(
    session: Session,
    tenant_id: str,
    *,
    action_id: int,
    closed_by: str,
    evidence: Mapping[str, Any],
    as_of_date: date | None = None,
) -> ActionCloseResult:
    """按三级核验契约关闭行动：A 级核实 ERP 表、B 级服务端重算、跨角色计数同步关闭原信号。"""
    t_id, s_role, s_user = _require_rls_session_context(
        session, tenant_id, expected_user_id=_require_non_empty_str(closed_by, "closed_by")
    )
    if isinstance(action_id, bool) or not isinstance(action_id, int) or action_id <= 0:
        raise ValueError("action_id 必须为正整数")
    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    eff_date = as_of_date if as_of_date is not None else today_sh
    min_eff_date = today_sh - timedelta(days=LEVEL_A_VERIFY_MAX_AGE_DAYS)
    if eff_date > today_sh or eff_date < min_eff_date:
        raise ValueError(
            f"核验日期 {eff_date.isoformat()} 超出服务端有效时间窗 "
            f"[{min_eff_date.isoformat()}, {today_sh.isoformat()}]"
        )

    if s_role == "sales":
        cur = (
            session.execute(
                text(
                    "SELECT a.action_id, a.signal_id, a.status, a.verification_level,"
                    "       a.billing_customer_id, a.created_at, s.entity_type, s.entity_id,"
                    "       s.signal_code,"
                    "       s.billing_customer_id AS sig_billing_customer_id"
                    " FROM act_action_records a"
                    " LEFT JOIN sig_signal_events s"
                    "   ON s.tenant_id = a.tenant_id AND s.signal_id = a.signal_id"
                    " WHERE a.tenant_id = :t AND a.action_id = :aid"
                ),
                {"t": t_id, "aid": action_id},
            )
            .mappings()
            .first()
        )
    else:
        cur = (
            session.execute(
                text(
                    "SELECT a.action_id, a.signal_id, a.status, a.verification_level,"
                    "       a.billing_customer_id, a.created_at, s.entity_type, s.entity_id,"
                    "       s.signal_code,"
                    "       s.billing_customer_id AS sig_billing_customer_id"
                    " FROM act_action_records a"
                    " LEFT JOIN sig_signal_events s"
                    "   ON s.tenant_id = a.tenant_id AND s.signal_id = a.signal_id"
                    " WHERE a.tenant_id = :t AND a.action_id = :aid FOR UPDATE OF a"
                ),
                {"t": t_id, "aid": action_id},
            )
            .mappings()
            .first()
        )
    if cur is None:
        raise LookupError(f"行动 {action_id} 不存在或当前权限不可见")
    if str(cur["status"]) in TERMINAL_ACTION_STATUSES:
        raise ValueError(f"行动 {action_id} 已处于终态 {cur['status']}，不可重复关闭")

    created_raw = cur["created_at"]
    if isinstance(created_raw, datetime):
        created_dt = (
            created_raw.astimezone(ZoneInfo("Asia/Shanghai")).date()
            if created_raw.tzinfo is not None
            else created_raw.date()
        )
    elif isinstance(created_raw, date):
        created_dt = created_raw
    else:
        created_dt = None
    sig_bc = (
        int(cur["sig_billing_customer_id"])
        if cur["sig_billing_customer_id"] is not None
        else None
    )

    vlevel = str(cur["verification_level"])
    validated_ev = validate_verification_evidence(vlevel, evidence, as_of_date=eff_date)

    if vlevel == "A_direct_erp_doc":
        ver_dt = date.fromisoformat(str(validated_ev["verified_at"])[:10])
        if ver_dt > today_sh or ver_dt < min_eff_date:
            raise ValueError(
                f"verified_at={ver_dt.isoformat()} 超出服务端有效核验窗 "
                f"[{min_eff_date.isoformat()}, {today_sh.isoformat()}]"
            )
        binding_meta = _verify_level_a_docs_in_db(
            session,
            t_id,
            validated_ev["doc_type"],
            validated_ev["erp_doc_nos"],
            as_of_date=eff_date,
            billing_customer_id=(
                int(cur["billing_customer_id"])
                if cur["billing_customer_id"] is not None
                else None
            ),
            entity_type=str(cur["entity_type"]) if cur["entity_type"] is not None else None,
            entity_id=str(cur["entity_id"]) if cur["entity_id"] is not None else None,
            action_created_at=cur["created_at"],
            signal_code=str(cur["signal_code"]) if cur["signal_code"] is not None else None,
            signal_billing_customer_id=sig_bc,
            server_today=today_sh,
        )
        if cur["signal_code"] == "sf_02":
            if validated_ev["doc_type"] != "payment" or not session.scalar(
                text("SELECT public.fn_action_payment_cleared(:t, :sid, :docs, :cutoff)"),
                {
                    "t": t_id,
                    "sid": cur["signal_id"],
                    "docs": validated_ev["erp_doc_nos"],
                    "cutoff": date.fromisoformat(validated_ev["verified_at"][:10]),
                },
            ):
                raise ValueError("请提交本次异常对应的收款单，关联有效销售单并完成核销后才能结案。")
            binding_meta["payment_allocations_verified"] = True
        validated_ev["erp_verified_by_db"] = True
        validated_ev["verified_doc_binding"] = binding_meta
    elif vlevel == "B_indirect_observation":
        win_days = int(validated_ev["observation_window_days"])
        obs_start = eff_date - timedelta(days=win_days - 1)
        if created_dt is not None and obs_start < created_dt:
            raise ValueError(
                f"B 级核验观测起始日 {obs_start.isoformat()}"
                f"（as_of_date={eff_date.isoformat()}，窗口 {win_days} 天）"
                f"早于行动创建日 {created_dt.isoformat()}，禁止回拨观测窗或用行动前数据提前结案"
            )
        base_val, obs_val, scope_meta = _compute_level_b_metric_from_db(
            session,
            t_id,
            metric_key=validated_ev["metric_key"],
            window_days=win_days,
            as_of_date=eff_date,
            billing_customer_id=(
                int(cur["billing_customer_id"])
                if cur["billing_customer_id"] is not None
                else None
            ),
            entity_type=str(cur["entity_type"]) if cur["entity_type"] is not None else None,
            entity_id=str(cur["entity_id"]) if cur["entity_id"] is not None else None,
            signal_billing_customer_id=sig_bc,
        )
        # 若调用方提交了自填数字且与服务端真实重算不符，直接拒绝（防数字造假）
        if "baseline_value" in validated_ev and not math.isclose(
            float(validated_ev["baseline_value"]), base_val, abs_tol=1e-6
        ):
            raise ValueError(
                f"B 级观测 baseline_value={validated_ev['baseline_value']} "
                f"与真实库重算值 {base_val} 不符"
            )
        if "observed_value" in validated_ev and not math.isclose(
            float(validated_ev["observed_value"]), obs_val, abs_tol=1e-6
        ):
            raise ValueError(
                f"B 级观测 observed_value={validated_ev['observed_value']} "
                f"与真实库重算值 {obs_val} 不符"
            )
        mkey = validated_ev["metric_key"]
        if mkey in ("order_count", "active_store_count") and not (obs_val > base_val):
            raise ValueError(
                f"B 级核验未达改善要求：{mkey} 观测期 {obs_val} 未高于基期 {base_val}，不可闭环"
            )
        if mkey == "net_sales_cents" and not (obs_val > base_val and obs_val > 0):
            raise ValueError(
                f"B 级核验未达改善要求：net_sales_cents 观测期 {obs_val} "
                f"未高于基期 {base_val} 且大于 0，不可闭环"
            )
        if mkey == "return_count" and not (obs_val < base_val):
            raise ValueError(
                f"B 级核验未达改善要求：return_count 观测期 {obs_val} "
                f"未低于基期 {base_val}，不可闭环"
            )
        validated_ev["baseline_value"] = base_val
        validated_ev["observed_value"] = obs_val
        validated_ev["computed_by_server"] = True
        validated_ev["observation_scope"] = scope_meta
        validated_ev["as_of_date"] = eff_date.isoformat()
    elif vlevel == "C_owner_report" and validated_ev["reported_by"] != s_user:
        raise PermissionError("C 级自报的 reported_by 必须与当前会话用户一致")

    try:
        if s_role == "sales":
            session.execute(
                text(
                    "SELECT fn_sales_update_own_action("
                    " :t, :aid, 'verified_closed', CAST(:ev AS jsonb))"
                ),
                {
                    "t": t_id,
                    "aid": action_id,
                    "ev": json.dumps(validated_ev, ensure_ascii=False),
                },
            )
            row = (
                session.execute(
                    text(
                        "SELECT action_id, tenant_id, signal_id, card_id, selected_option,"
                        "       owner_role, owner_user_id, billing_customer_id,"
                        "       status, verification_level, verification_evidence,"
                        "       due_date, closed_at, closed_by,"
                        "       decision_title, decision_detail, source_ref, idempotency_key"
                        " FROM act_action_records"
                        " WHERE tenant_id = :t AND action_id = :aid"
                    ),
                    {"t": t_id, "aid": action_id},
                )
                .mappings()
                .one()
            )
        else:
            row = (
                session.execute(
                    text(
                        """
UPDATE act_action_records
SET status = 'verified_closed',
    verification_evidence = CAST(:ev AS jsonb),
    closed_at = now(),
    closed_by = :actor,
    updated_at = now()
WHERE tenant_id = :t AND action_id = :aid
RETURNING action_id, tenant_id, signal_id, card_id, selected_option,
          owner_role, owner_user_id, billing_customer_id,
          status, verification_level, verification_evidence,
          due_date, closed_at, closed_by,
          decision_title, decision_detail, source_ref, idempotency_key
"""
                    ),
                    {
                        "t": t_id,
                        "aid": action_id,
                        "ev": json.dumps(validated_ev, ensure_ascii=False),
                        "actor": s_user,
                    },
                )
                .mappings()
                .one()
            )
    except IntegrityError as exc:
        msg = str(getattr(exc, "orig", exc)).splitlines()[0]
        if "Level A inventory anomaly not resolved in DB" in msg:
            raise ValueError(
                "A 级核验失败：目标仓/SKU 异常库存尚未解决（需确认负库存已归零或提供盘点消除单）"
            ) from None
        if "Level A doc_type" in msg or "Level A payment evidence not reconciled" in msg:
            raise ValueError(f"A 级核验失败：{msg}") from None
        if "Level B " in msg:
            raise ValueError(f"B 级核验失败：{msg}") from None
        raise
    action = _row_to_action(row)

    disclosures: list[str] = []
    if vlevel == "C_owner_report":
        disclosures.append(
            f"行动 #{action.action_id} 为 C 级责任人自报关闭（未由 ERP 实单自动核验），"
            "已显式标明自报口径"
        )

    # 业务员仅调用恒验本人可见性的只读计数函数；职员调用跨角色关闭函数
    if s_role == "sales":
        remaining_open = int(
            session.execute(
                text("SELECT public.fn_sales_count_open_actions_for_signal(:t, :sid)"),
                {"t": t_id, "sid": action.signal_id},
            ).scalar()
            or 0
        )
        signal_closed = False
    else:
        sync_row = (
            session.execute(
                text(
                    "SELECT remaining_open, signal_closed"
                    " FROM fn_sync_signal_closure_if_no_open_actions(:t, :sid)"
                ),
                {"t": t_id, "sid": action.signal_id},
            )
            .mappings()
            .one()
        )
        remaining_open = int(sync_row["remaining_open"] or 0)
        signal_closed = bool(sync_row["signal_closed"])
    if not signal_closed:
        if remaining_open > 0:
            disclosures.append(
                f"原信号 #{action.signal_id} 尚有 {remaining_open} 项关联行动未闭环，"
                "信号保持开放状态"
            )
        elif s_role == "sales":
            disclosures.append(
                f"行动 #{action.action_id} 已关闭，业务员无权关闭原信号 #{action.signal_id}，"
                "待主管/财务复核关闭信号"
            )

    return ActionCloseResult(
        action=action,
        signal_closed=signal_closed,
        remaining_open_actions=remaining_open,
        disclosures=tuple(disclosures),
    )


def _card_options_payload(card: StrategyCard) -> tuple[dict[str, str], ...]:
    return tuple(
        {"option_id": opt.option_id, "label": opt.label, "tradeoff": opt.tradeoff}
        for opt in card.candidate_actions
    )


def get_role_home_today_todos(
    session: Session,
    tenant_id: str,
    *,
    role: str,
    user_id: str,
    as_of_date: date,
    daily_push_cap: int = MAX_DAILY_PUSH_CAP,
    unlocked_capability_bits: Iterable[str] | None = None,
    library: StrategyCardLibrary | None = None,
    allow_admin_role_lens: bool = False,
    include_all: bool = False,
    limit: int | None = None,
    offset: int = 0,
) -> RoleHomeReport:
    """生成岗位首页“今日要办”（强制绑定会话 GUC + RLS 隔离 + 支持全量/分页与防刷屏限额）。"""
    clean_role = _require_non_empty_str(role, "role")
    if clean_role not in VALID_OWNER_ROLES and clean_role != "admin":
        raise ValueError(f"非法岗位角色: {clean_role!r}")
    clean_uid = _require_non_empty_str(user_id, "user_id")
    t_id, _s_role, _s_user = _require_rls_session_context(
        session,
        tenant_id,
        expected_role=clean_role,
        expected_user_id=clean_uid,
        allow_admin_role_lens=allow_admin_role_lens,
    )
    if isinstance(daily_push_cap, bool) or not isinstance(daily_push_cap, int):
        raise ValueError("daily_push_cap 必须为整数")
    if daily_push_cap < 1:
        raise ValueError("daily_push_cap 必须 >= 1")
    if offset < 0:
        raise ValueError("offset 不能为负")
    if limit is not None and limit < 1:
        raise ValueError("limit 必须 >= 1")

    disclosures: list[str] = []
    if include_all:
        effective_cap = limit if limit is not None else max(daily_push_cap, MAX_DAILY_PUSH_CAP)
    else:
        effective_cap = min(daily_push_cap, MAX_DAILY_PUSH_CAP)
        if daily_push_cap > MAX_DAILY_PUSH_CAP:
            disclosures.append(
                f"daily_push_cap={daily_push_cap} 超过防刷屏硬上限 {MAX_DAILY_PUSH_CAP}，"
                f"已钳位为 {effective_cap}"
            )

    lib = library if library is not None else load_strategy_cards()
    candidates: list[tuple[tuple[int, int, int, int, int, int], RoleHomeTodoItem]] = []
    handled_signal_ids: set[int] = set()

    # 1) 查询当前角色/个人名下未关闭行动（严格由调用方 RLS 会话过滤）
    action_rows: list[Mapping[Any, Any]] = []
    try:
        with session.begin_nested():
            params: dict[str, Any] = {"t": t_id, "role": clean_role, "uid": clean_uid}
            role_filter = ""
            if clean_role == "sales":
                role_filter = " AND a.owner_role = 'sales' AND a.owner_user_id = :uid"
            elif clean_role in ("ops", "scm"):
                role_filter = " AND a.owner_role = :role"
            rows = (
                session.execute(
                    text(
                        f"""
SELECT a.action_id, a.signal_id, a.card_id, a.selected_option,
       a.owner_role, a.owner_user_id, a.status, a.verification_level, a.due_date,
       a.decision_title, a.decision_detail,
       s.signal_code, s.severity, s.title, s.detail, s.amount_cents, s.evidence_docs
FROM act_action_records a
LEFT JOIN sig_signal_events s
  ON s.tenant_id = a.tenant_id AND s.signal_id = a.signal_id
WHERE a.tenant_id = :t
  AND a.status IN ('open', 'in_progress')
  {role_filter}
ORDER BY a.due_date ASC, a.action_id ASC
"""
                    ),
                    params,
                )
                .mappings()
                .all()
            )
            action_rows = list(rows)
    except SQLAlchemyError as exc:
        disclosures.append(
            f"行动闭环表查询受限（{exc.__class__.__name__}），今日行动待办未完整呈现"
        )

    for row in action_rows:
        sig_id = int(row["signal_id"])
        handled_signal_ids.add(sig_id)
        sig_code = str(row["signal_code"]) if row["signal_code"] is not None else "unknown"
        # 若父信号对业务员隐藏（unknown）或不在业务员白名单，保守不透出敏感金额与卡选项
        if clean_role == "sales" and sig_code not in SALES_ALLOWED_SIGNALS:
            disclosures.append(f"行动 #{row['action_id']} 关联原信号权限受限，已脱敏折叠详情")
            continue
        due_dt: date = row["due_date"]
        is_overdue = due_dt < as_of_date
        sev = str(row["severity"]) if row["severity"] is not None else "high"
        amt = int(row["amount_cents"]) if row["amount_cents"] is not None else None
        raw_docs = row["evidence_docs"]
        docs = tuple(str(d) for d in raw_docs) if isinstance(raw_docs, list) else ()
        card = lib.get(str(row["card_id"]))
        opts = (
            _card_options_payload(card)
            if card is not None and not card.is_expired(as_of_date)
            else ()
        )
        is_sf = 0 if sig_code in SAFETY_FLOOR_SIGNAL_CODES else 1
        sort_key = (
            0 if is_overdue else 1,
            is_sf,
            _SEVERITY_RANK.get(sev, 9),
            due_dt.toordinal(),
            -(amt if amt is not None else -1),
            int(row["action_id"]),
        )
        d_title = (
            str(row["decision_title"])
            if row.get("decision_title") is not None
            else None
        )
        d_detail = (
            str(row["decision_detail"])
            if row.get("decision_detail") is not None
            else None
        )
        candidates.append(
            (
                sort_key,
                RoleHomeTodoItem(
                    item_kind="action",
                    ref_id=int(row["action_id"]),
                    signal_code=sig_code,
                    severity=sev,
                    title=(
                        d_title
                        or (
                            str(row["title"])
                            if row["title"] is not None
                            else f"行动#{row['action_id']}"
                        )
                    ),
                    detail=(
                        d_detail
                        or (
                            str(row["detail"])
                            if row["detail"] is not None
                            else str(row["selected_option"])
                        )
                    ),
                    is_overdue=is_overdue,
                    due_date=due_dt,
                    amount_cents=None if clean_role == "sales" and sig_code == "S2" else amt,
                    card_id=str(row["card_id"]),
                    candidate_options=opts,
                    verification_level=str(row["verification_level"]),
                    evidence_docs=docs,
                    status=str(row["status"]),
                    selected_option=str(row["selected_option"]),
                    owner_role=str(row["owner_role"]),
                    owner_user_id=str(row["owner_user_id"]),
                    decision_title=d_title,
                    decision_detail=d_detail,
                ),
            )
        )

    # 2) 查询尚未建立行动的开放信号并匹配策略卡
    signal_rows: list[Mapping[Any, Any]] = []
    try:
        with session.begin_nested():
            rows = (
                session.execute(
                    text(
                        """
SELECT s.signal_id, s.signal_code, s.severity, s.title, s.detail, s.amount_cents, s.evidence_docs,
       s.entity_type, s.entity_id,
       COALESCE(c_bc.name, c_ent.name) AS customer_name
FROM sig_signal_events s
LEFT JOIN std_customers c_bc
  ON c_bc.tenant_id = s.tenant_id AND c_bc.customer_id = s.billing_customer_id
LEFT JOIN std_customers c_ent
  ON c_ent.tenant_id = s.tenant_id
 AND s.entity_type = 'customer'
 AND c_ent.customer_id::text = s.entity_id
WHERE s.tenant_id = :t AND s.status = 'open'
ORDER BY s.signal_id ASC
"""
                    ),
                    {"t": t_id},
                )
                .mappings()
                .all()
            )
            signal_rows = list(rows)
    except SQLAlchemyError as exc:
        disclosures.append(
            f"异常信号表查询受限（{exc.__class__.__name__}），待响应信号未完整呈现"
        )

    for row in signal_rows:
        sig_id = int(row["signal_id"])
        if sig_id in handled_signal_ids:
            continue
        sig_code = str(row["signal_code"])
        if clean_role == "sales" and sig_code not in SALES_ALLOWED_SIGNALS:
            continue
        cards, card_discs = lib.match_for_signal(
            sig_code,
            as_of_date=as_of_date,
            unlocked_capability_bits=unlocked_capability_bits,
        )
        primary_card = cards[0] if cards else None
        # 按岗位先过滤，避免为不展示给该角色的信号泄露无关策略卡披露（Opus P2）
        if (
            primary_card is not None
            and clean_role in ("ops", "scm", "sales")
            and primary_card.decision_owner_role != clean_role
        ):
            continue
        disclosures.extend(card_discs)
        sev = str(row["severity"])
        amt = int(row["amount_cents"]) if row["amount_cents"] is not None else None
        raw_docs = row["evidence_docs"]
        docs = tuple(str(d) for d in raw_docs) if isinstance(raw_docs, list) else ()
        is_sf = 0 if sig_code in SAFETY_FLOOR_SIGNAL_CODES else 1
        sort_key = (
            1,
            is_sf,
            _SEVERITY_RANK.get(sev, 9),
            as_of_date.toordinal() + 1,
            -(amt if amt is not None else -1),
            sig_id,
        )
        raw_title = str(row["title"])
        cname = str(row.get("customer_name") or "").strip()
        eid = str(row.get("entity_id") or "").strip()
        if cname and cname not in raw_title:
            sig_title = f"「{cname}」{raw_title}"
        elif eid and eid not in raw_title:
            sig_title = f"[{eid}] {raw_title}"
        else:
            sig_title = raw_title
        candidates.append(
            (
                sort_key,
                RoleHomeTodoItem(
                    item_kind="signal",
                    ref_id=sig_id,
                    signal_code=sig_code,
                    severity=sev,
                    title=sig_title,
                    detail=str(row["detail"]),
                    is_overdue=False,
                    due_date=None,
                    amount_cents=None if clean_role == "sales" and sig_code == "S2" else amt,
                    card_id=primary_card.card_id if primary_card is not None else None,
                    candidate_options=(
                        _card_options_payload(primary_card) if primary_card is not None else ()
                    ),
                    verification_level=(
                        primary_card.verification_level if primary_card is not None else None
                    ),
                    evidence_docs=docs,
                ),
            )
        )

    candidates.sort(key=lambda pair: pair[0])
    total_count = len(candidates)
    if include_all:
        end_idx = offset + limit if limit is not None else total_count
        selected = candidates[offset:end_idx]
        top_items = tuple(item for _, item in selected)
        effective_cap = len(top_items) if limit is None else limit
        overflow = max(0, total_count - (offset + len(top_items)))
    else:
        top_items = tuple(item for _, item in candidates[:effective_cap])
        overflow = max(0, total_count - len(top_items))
        if overflow > 0:
            disclosures.append(
                f"今日共有 {total_count} 项待办，按上限 {effective_cap} 条展示，"
                f"其余 {overflow} 项已折叠"
            )

    return RoleHomeReport(
        role=clean_role,
        user_id=clean_uid,
        as_of_date=as_of_date,
        effective_push_cap=effective_cap,
        items=top_items,
        overflow_count=overflow,
        disclosures=tuple(dict.fromkeys(disclosures)),
        total_count=total_count,
    )
