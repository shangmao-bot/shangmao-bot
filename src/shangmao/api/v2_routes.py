"""V2.0 产品入口路由：/v2 工作台外壳 + /api/v2/*（V2-WO-04.5）。

安全铁律：
1. 复用驾驶舱三条认证链（企微中间件 / 本机 Basic / 合成 Demo），身份三元组只来自服务端绑定；
2. 全部取数与写入都在 viewer 自己的 rls_session 内执行，
   actor / closed_by / user_id 恒取 viewer.user_id，绝不信任请求体或查询参数伪造的用户与岗位；
3. 写操作三重门禁：Demo 只读 + 岗位白名单 + 严格同源 CSRF（与 require_write_allowed 同口径）；
4. sales 载荷强制剥离敏感键；财务视角仅限 boss / finance / admin；
5. 锁文件 Fail-Closed：存在但完整性校验失败直接阻断，绝不静默回落 V1.2。
"""

from __future__ import annotations

import contextlib
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shangmao.actions.loop import (
    MAX_DAILY_PUSH_CAP,
    create_action_from_signal,
    get_role_home_today_todos,
    transition_action_status,
    verify_and_close_action,
)
from shangmao.api import cloud_advisor as _cloud_advisor
from shangmao.api.cockpit_auth import (
    ALL_ROLES,
    FINANCE_ROLES,
    ROLE_FORBIDDEN_KEY_FRAGMENTS,
    SENSITIVE_SALES_KEY_FRAGMENTS,
    STAFF_ROLE_SET,
    ViewerContext,
    build_login_redirect,
    contains_sensitive_sales_keys,
    needs_login_redirect,
    require_roles,
    resolve_viewer,
    try_resolve_viewer,
)
from shangmao.api.legal import inject_agpl_footer
from shangmao.config import config_directory
from shangmao.db.engine import app_engine
from shangmao.db.session import http_readonly_rls_session, rls_session
from shangmao.diagnosis import (
    BusinessPosture,
    approve_learning_proposal_db,
    build_backtest_report_from_erp_rolling,
    build_boss_evolution_card_db,
    build_candidate_learning_pack_from_proposals,
    diagnose_case_from_db,
    diagnose_credit_stuffing_from_db,
    diagnose_hidden_churn_from_db,
    diagnose_people_supply_from_db,
    diagnose_whitespace_from_db,
    evaluate_promotion_gate,
    export_desensitized_kb_sync_pack_db,
    export_v3_feedback_pack_db,
    list_registered_skills,
    load_candidate_algorithm_proposals,
    load_local_diag_client,
    parse_identity_registry,
    preview_v3_feedback_pack_db,
    record_diagnosis_snapshot_db,
    reject_learning_proposal_db,
    render_report_for_role,
    resolve_instance_secret,
    rollback_skill_policy_db,
    run_diagnosis_benchmark,
    run_flywheel_demo,
    run_flywheel_learning_cycle_db,
    run_meta_thinking_diagnosis_from_db,
    submit_diagnosis_feedback_db,
)
from shangmao.diagnosis.flywheel import FeedbackDecision
from shangmao.diagnosis.flywheel_store import BOSS_APPROVAL_ROLES, FLYWHEEL_STAFF_ROLES
from shangmao.eval_v2.blind_ab_and_shadow import evaluate_shadow_run_acceptance_db
from shangmao.eval_v2.rolling_backtest import (
    BACKTEST_ALLOWED_ROLES,
    MetricScope,
    run_erp_rolling_backtest_db,
)
from shangmao.finance.inversion_wave2 import scan_three_level_inversions_db
from shangmao.finance.rebate_tier_tracker import (
    BrandRebateProtocol,
    RebateTierStep,
    evaluate_brand_rebate_tiers_db,
)
from shangmao.finance.v2_wave1 import (
    audit_promo_subsidy_double_counting,
    audit_voucher_conservation,
    evaluate_self_funded_campaign_roi,
)
from shangmao.im.v2_commands import ACK_TARGET_STATUS, IGNORE_TARGET_STATUS
from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
from shangmao.knowledge.judgment_kb import (
    AUTHORITY_LABELS,
    BOSS_WRITE_ROLES,
    DOMAIN_LABELS,
    REVISION_READ_ROLES,
    VISIBILITY_LABELS,
    archive_judgment_rule,
    list_judgment_revisions,
    list_judgment_rules,
    rollback_judgment_rule,
    upsert_judgment_rule,
)
from shangmao.reconcile.master_dirty_checks import (
    MASTER_DIRTY_CHECKS,
    sanitize_master_dirty_for_role,
    scan_master_dirty_db,
)
from shangmao.reconcile.safety_floor import (
    SAFETY_FLOOR_INVARIANTS,
    SafetyFloorAlert,
    evaluate_safety_floor,
)
from shangmao.roles.ontology import list_visible_role_ontologies
from shangmao.sandbox_whatif.engine import WhatIfLevers, run_historical_whatif_sandbox
from shangmao.sandbox_whatif.guard import SANDBOX_ALLOWED_ROLES
from shangmao.semantic.gross_margin_waterfall import (
    compute_gross_margin_waterfall_db,
    render_waterfall_summary,
)
from shangmao.v2_config import (
    SAFETY_FLOOR_IDS,
    CompiledConfig,
    ConfigCandidate,
    ConfigLintError,
    compile_config,
    load_v2_config_or_none,
)
from shangmao.v2_config.compiler import render_explanation_sheet
from shangmao.v2_runtime import (
    V2RuntimeContext,
    load_v2_runtime_context,
    sanitize_safety_floor_for_role,
    sanitize_today_actions_for_non_finance,
)

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_STATIC_V2 = Path(__file__).parent / "static" / "v2"

_LOCK_FILENAME = "effective_config.lock.yaml"
_TENANT_DIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
_HARD_MAX_MISSING_COST_RATIO = Decimal("0.05")
_DEFAULT_SPLIT_DIMENSION = "brand_x_channel"
_VALID_DIRTY_CHECK_IDS: frozenset[str] = frozenset(c[0] for c in MASTER_DIRTY_CHECKS)
_VALID_SAFETY_INVARIANT_IDS: frozenset[str] = frozenset(inv[0] for inv in SAFETY_FLOOR_INVARIANTS)
_VALID_EXPIRY_TIERS: frozenset[str] = frozenset(
    {"expired", "ratio_breach", "tier_30d", "tier_45d", "tier_60d"}
)
_ALERT_SEVERITY_RANK: dict[str, int] = {"critical": 0, "high": 1, "warning": 2, "medium": 2}


class JudgmentRuleUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_code: str = Field(min_length=2, max_length=64)
    domain: Literal[
        "strategic_posture",
        "product_role",
        "customer_tier_credit",
        "boss_redline",
        "seasonal_rhythm",
    ]
    title: str = Field(min_length=2, max_length=120)
    rule_statement: str = Field(min_length=6, max_length=800)
    visibility_tier: Literal["public", "staff", "scm_cost", "fin_cost"] = "staff"
    allowed_roles: list[str] | None = None
    authority_level: Literal[
        "safety_floor",
        "company_rule",
        "verified_pattern",
        "industry_framing",
    ] = "company_rule"
    scope_type: Literal["company", "category", "brand", "sku", "customer", "channel", "route"] = (
        "company"
    )
    scope_value: str = Field(default="*", min_length=1, max_length=120)
    target_intents: list[str] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)
    counter_example: str = Field(default="", max_length=400)
    source_origin: Literal[
        "boss_manual",
        "onboarding_interview",
        "flywheel_promoted",
        "meeting_decision",
        "licensed_industry_law",
    ] = "boss_manual"
    source_ref: str = Field(default="", max_length=200)
    status: Literal["draft", "active", "archived"] = "active"
    valid_from: date | None = None
    valid_to: date | None = None
    review_by_date: date | None = None
    reason: str = Field(default="", max_length=300)


class JudgmentRuleArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="", max_length=300)


class KbFeedbackV3ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_sha256: str = Field(min_length=64, max_length=64)


class JudgmentRuleRollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_version: int = Field(ge=1)
    reason: str = Field(default="", max_length=300)


class OntologyExceptionUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    process_code: str = Field(min_length=2, max_length=80)
    scope_type: Literal["company", "customer", "warehouse", "category", "sku", "route", "rep"]
    scope_value: str = Field(min_length=1, max_length=160)
    reason: str = Field(default="", max_length=400)
    valid_from: date | None = None
    review_by_date: date | None = None
    preview_token: str | None = Field(default=None, max_length=128)


class OntologyGrantRepScopeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: int = Field(gt=0)
    rep_user_id: str = Field(min_length=1, max_length=120)
    product_line_id: str = Field(default="ALL", min_length=1, max_length=64)
    valid_from: date | None = None
    reason: str = Field(default="三本体卡3确认归属划转", max_length=300)
    preview_token: str | None = Field(default=None, max_length=128)


class OntologyRevokeRepScopeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grant_event_id: str | None = Field(default=None, max_length=128)
    customer_id: int | None = Field(default=None, gt=0)
    rep_user_id: str | None = Field(default=None, max_length=120)
    product_line_id: str = Field(default="ALL", min_length=1, max_length=64)
    valid_to: date | None = None
    reason: str = Field(default="管理员撤销临时门店视野授权", max_length=300)


class OntologyRevokeExceptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="老板撤销流程特例白名单", max_length=300)


class OntologyRejectCandidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fingerprint: str | None = Field(default=None, max_length=128)
    link_type: Literal["OWNERSHIP_DRIFT", "DUPLICATE_CUSTOMER"] = "OWNERSHIP_DRIFT"
    from_natural_key: str = Field(min_length=1, max_length=200)
    to_natural_key: str = Field(min_length=1, max_length=200)
    reason: str = Field(default="属临时帮忙或无需处理", min_length=2, max_length=300)


class OntologyRepAliasUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_ref: str = Field(min_length=1, max_length=120)
    canonical_rep_user_id: str = Field(min_length=1, max_length=120)
    reason: str = Field(default="三本体卡1员工编码/别名归一", max_length=300)
    preview_token: str | None = Field(default=None, max_length=128)


class OntologyActionPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: Literal["GRANT_REP_SCOPE", "UPSERT_PROCESS_EXCEPTION", "UPSERT_REP_ALIAS"]
    payload: dict[str, Any]
    as_of_date: date | None = None


def _safety_alert_sort_key(alert: SafetyFloorAlert) -> tuple[int, int, int, str, str]:
    sev_rank = _ALERT_SEVERITY_RANK.get(alert.severity, 9)
    has_amt = 0 if alert.amount_cents is not None else 1
    neg_amt = -(alert.amount_cents) if alert.amount_cents is not None else 0
    first_doc = alert.evidence_docs[0] if alert.evidence_docs else ""
    return (sev_rank, has_amt, neg_amt, alert.invariant_id, first_doc)


_SALES_MD_SENSITIVE_RE = re.compile(
    "|".join(re.escape(frag) for frag in SENSITIVE_SALES_KEY_FRAGMENTS)
    + r"|成本|毛利|返利|出网|补贴|费用",
    re.IGNORECASE,
)
_NO_LOCK_MARKDOWN = "当前租户尚未编译 V2.0 参数锁文件，沿用 V1.2 默认口径。"
_SALES_REDACTED_MARKDOWN = (
    "当前岗位（sales）仅可见基础表达口径参数；成本、毛利、返利与出网等敏感参数不对业务员开放。"
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateActionRequest(_StrictModel):
    signal_id: int = Field(gt=0)
    card_id: str = Field(min_length=1)
    selected_option: str = Field(min_length=1)
    owner_user_id: str = Field(min_length=1)
    due_date: date
    as_of_date: date | None = None
    owner_role_override: str | None = None
    billing_customer_id: int | None = Field(default=None, gt=0)


class AckActionRequest(_StrictModel):
    as_of_date: date | None = None


class IgnoreActionRequest(_StrictModel):
    reason: str
    as_of_date: date | None = None

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason 不能为空")
        return cleaned


class VerifyCloseActionRequest(_StrictModel):
    evidence: dict[str, Any]
    as_of_date: date | None = None


class RebateTierStepIn(_StrictModel):
    threshold_cents: int = Field(gt=0)
    rate: str = Field(min_length=1)


class RebateProtocolIn(_StrictModel):
    brand: str = Field(min_length=1)
    period: str = Field(min_length=7, max_length=7)
    written_protocol_ref: str | None = None
    valid_from: date | None = None
    valid_to: date | None = None
    tier_mode: str = "cliff_all_units"
    protocol_basis: str = "erp_net_purchase"
    tiers: list[RebateTierStepIn] = Field(default_factory=list, max_length=12)
    max_local_sell_through_days: int = Field(default=30, ge=1, le=180)
    alert_gap_ratio: str | None = None

    @field_validator("period")
    @classmethod
    def _period_valid(cls, value: str) -> str:
        if not _MONTH_RE.fullmatch(value):
            raise ValueError(f"period 必须为严格 YYYY-MM 格式，收到 {value!r}")
        return value


class RebateTierEvalRequest(_StrictModel):
    as_of_date: date | None = None
    near_expiry_days: int = Field(default=45, ge=1, le=365)
    protocols: list[RebateProtocolIn] = Field(min_length=1, max_length=20)


class WhatIfSandboxRequest(_StrictModel):
    period: str = Field(min_length=7, max_length=7)
    price_change_bps: int = Field(default=0, ge=-5000, le=5000)
    free_gift_ratio: str = "0"
    extra_promo_fee_cents: int = Field(default=0, ge=0)
    commission_delta_bps: int = Field(default=0, ge=-2000, le=2000)
    volume_grid_bps: tuple[int, int, int] = (-1000, 0, 1000)
    brand_or_category: str | None = None


class ConfigCandidateIn(_StrictModel):
    key: str = Field(min_length=1)
    value: Any = None
    layer: str = Field(min_length=1)
    source: str = "ui_lint_preview"
    signoff_owner: str | None = None
    evidence_ref: str | None = None


class ConfigLintPreviewRequest(_StrictModel):
    candidates: list[ConfigCandidateIn] = Field(max_length=100)
    available_evidence_refs: list[str] = Field(default_factory=list, max_length=50)
    allowed_signoff_owners: list[str] = Field(default_factory=list, max_length=50)
    as_of_date: date | None = None


class MechanismDiagnosisRequest(_StrictModel):
    case_id: str = Field(default="CASE-ADHOC", min_length=1, max_length=64)
    store_canonical_key: str = Field(min_length=1, max_length=128)
    canonical_sku: str = Field(min_length=1, max_length=64)
    channel: str = Field(default="catering_qr_menu", min_length=1, max_length=64)
    channel_pattern: str = Field(default="digital_menu_ordering", min_length=1, max_length=64)
    pack_key: str | None = Field(default=None, max_length=128)
    window_start: date
    window_end: date
    terminal_observations: dict[str, list[dict[str, Any]]] | None = None
    extra_identity_registry: dict[str, list[dict[str, Any]]] | None = None
    terminal_data_authenticity: (
        Literal[
            "simulated",
            "erp_only_partial",
            "erp_plus_terminal_live",
            "desensitized_historical_case",
        ]
        | None
    ) = None


class GrowthDiagnosisRequest(_StrictModel):
    skill_id: Literal[
        "sellable_not_sold_whitespace",
        "apparent_churn_hidden_blocker",
        "credit_fueled_growth_or_stuffing",
        "sales_org_incentive_supply_diag",
    ]
    case_id: str = Field(default="CASE-GROWTH", min_length=1, max_length=64)
    store_canonical_key: str = Field(min_length=1, max_length=128)
    canonical_sku: str | None = Field(default=None, max_length=64)
    window_start: date | None = None
    window_end: date | None = None
    as_of_date: date | None = None
    lookback_days: int = Field(default=180, ge=30, le=730)
    baseline_start: date | None = None
    baseline_end: date | None = None
    credit_limit_cents: int | None = Field(default=None, ge=0)
    business_posture: BusinessPosture = "unspecified"
    record_snapshot: bool = False


class DiagnosisFeedbackRequest(_StrictModel):
    snapshot_id: str = Field(min_length=3, max_length=120)
    decision: FeedbackDecision
    feedback_date: date | None = None
    actual_fault_stage: str = Field(default="", max_length=80)
    actual_reason: str = Field(default="", max_length=400)
    feedback_id: str | None = Field(default=None, max_length=120)


class FlywheelCycleRequest(_StrictModel):
    as_of_date: date | None = None
    min_feedback_samples: int = Field(default=3, ge=1, le=200)
    min_erp_stores: int = Field(default=4, ge=2, le=200)
    min_incubation_cluster: int = Field(default=3, ge=2, le=50)
    erp_horizon_days: int = Field(default=14, ge=7, le=60)


class ProposalDecisionRequest(_StrictModel):
    decision_note: str = Field(default="", max_length=300)


class PolicyRollbackRequest(_StrictModel):
    reason: str = Field(default="", max_length=300)


class MetaThinkingRequest(_StrictModel):
    query: str = Field(min_length=2, max_length=1000)
    store_canonical_key: str = Field(min_length=1, max_length=128)
    case_id: str = Field(default="META-DIAG", min_length=1, max_length=64)
    as_of_date: date | None = None
    canonical_sku: str | None = Field(default=None, max_length=64)
    window_start: date | None = None
    window_end: date | None = None
    baseline_start: date | None = None
    baseline_end: date | None = None
    lookback_days: int = Field(default=180, ge=30, le=730)
    credit_limit_cents: int | None = Field(default=None, ge=0)
    business_posture: BusinessPosture = "unspecified"
    max_skills: int = Field(default=3, ge=1, le=3)


class RollingBacktestRequest(_StrictModel):
    history_start: date | None = None
    history_end: date | None = None
    train_window_days: int = Field(default=28, ge=7, le=180)
    horizon_days: int = Field(default=7, ge=1, le=60)
    embargo_days: int = Field(default=0, ge=0, le=30)
    top_k: int = Field(default=20, ge=1, le=200)
    min_folds: int = Field(default=2, ge=1, le=24)
    min_samples: int = Field(default=5, ge=1, le=10000)
    metric_scope: MetricScope = "item"
    max_missing_cost_ratio: str = Field(default="0.10", max_length=16)
    require_return_coverage: bool = False
    candidate_strategy_id: str | None = Field(default=None, max_length=64)


_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _today_shanghai() -> date:
    return datetime.now(_SHANGHAI_TZ).date()


def _parse_finite_decimal(raw: str, name: str) -> Decimal:
    try:
        dec = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise ValueError(f"{name} 不是合法小数: {raw!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{name} 不能为 NaN 或 Inf")
    return dec


def _lock_readonly_tx(session: Session) -> None:
    """在当前事务内激活并校验 PG 内核只读锁（严禁写操作逃逸）。"""
    session.execute(text("SELECT set_config('transaction_read_only', 'on', true)"))
    mode = str(session.execute(text("SHOW transaction_read_only")).scalar() or "").strip().lower()
    if mode != "on":
        raise PermissionError(f"只读事务内核锁未生效（transaction_read_only={mode!r}）")


def _json_safe(value: Any) -> Any:
    """安全序列化：Decimal 转 str、date/datetime 转 isoformat、枚举转值、dataclass 展开为字典。"""
    if isinstance(value, Enum):
        return _json_safe(value.value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _json_safe(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in value]
    return value


def _is_sensitive_key(key: Any) -> bool:
    return bool(contains_sensitive_sales_keys({str(key): None}))


def _strip_sensitive_keys(payload: Any) -> Any:
    """递归移除 sales 禁止出现的敏感键（与 contains_sensitive_sales_keys 同一判定口径）。"""
    if isinstance(payload, dict):
        return {k: _strip_sensitive_keys(v) for k, v in payload.items() if not _is_sensitive_key(k)}
    if isinstance(payload, list):
        return [_strip_sensitive_keys(v) for v in payload]
    return payload


def _strip_forbidden_keys_for_role(payload: Any, role: str) -> Any:
    """递归移除指定岗位禁止出现的敏感键（Z-P2-01，与 ROLE_FORBIDDEN_KEY_FRAGMENTS 同口径）。"""
    fragments = ROLE_FORBIDDEN_KEY_FRAGMENTS.get(role, SENSITIVE_SALES_KEY_FRAGMENTS)
    if not fragments:
        return payload
    if isinstance(payload, dict):
        return {
            k: _strip_forbidden_keys_for_role(v, role)
            for k, v in payload.items()
            if not any(frag in str(k).lower() for frag in fragments)
        }
    if isinstance(payload, list):
        return [_strip_forbidden_keys_for_role(v, role) for v in payload]
    return payload


def _raise_http(exc: Exception) -> NoReturn:
    """把领域层异常映射为 HTTP 状态：403 无权 / 404 不存在 / 409 冲突 / 422 校验失败。"""
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, PermissionError):
        raise HTTPException(403, str(exc)) from None
    if isinstance(exc, IntegrityError):
        first_line = str(getattr(exc, "orig", exc)).splitlines()[0]
        raise HTTPException(409, f"数据冲突：{first_line}") from exc
    if isinstance(exc, (ValueError, KeyError, TypeError, InvalidOperation)):
        raise HTTPException(422, str(exc)) from None
    if isinstance(exc, LookupError):
        raise HTTPException(404, str(exc)) from None
    raise exc


def _require_same_origin_csrf(request: Request) -> None:
    csrf_hdr = request.headers.get("X-SMB-CSRF", "")
    origin = request.headers.get("Origin", "")
    host = request.headers.get("Host", "")
    if origin:
        parsed = urlparse(origin)
        if not host or parsed.scheme not in ("http", "https") or parsed.netloc != host:
            raise HTTPException(403, "跨站写请求已被拒绝")
    elif csrf_hdr != "1":
        raise HTTPException(403, "缺少同源校验头（X-SMB-CSRF）")


def _require_v2_action_write(
    request: Request, viewer: ViewerContext, allowed_roles: frozenset[str]
) -> None:
    """V2 写操作门禁：Demo/只读令牌只读 + 岗位白名单 + 严格同源 CSRF。"""
    if viewer.is_demo:
        raise HTTPException(403, "演示模式只读，禁止提交 V2.0 行动操作")
    if viewer.read_only_token:
        raise HTTPException(403, "只读 API 令牌禁止提交 V2.0 行动操作")
    require_roles(viewer, allowed_roles, label="V2.0 行动闭环写入")
    _require_same_origin_csrf(request)


def _require_v2_readonly_post(
    request: Request, viewer: ViewerContext, allowed_roles: frozenset[str], *, label: str
) -> None:
    """纯只读试算/预演 POST 门禁：岗位白名单 + 同源 CSRF（零数据库写入，支持 Demo 只读体验）。"""
    require_roles(viewer, allowed_roles, label=label)
    _require_same_origin_csrf(request)


def _lock_tenant_dir(root: Path, tenant_id: str) -> Path | None:
    """定位锁文件目录（优先 <root>/<tenant_id>/，含断链符号链接亦触发 Fail-Closed）。"""
    candidates: list[Path] = []
    if _TENANT_DIR_RE.fullmatch(tenant_id):
        candidates.append(root / tenant_id)
    candidates.append(root)
    for candidate in candidates:
        lock_file = candidate / _LOCK_FILENAME
        if lock_file.exists() or lock_file.is_symlink():
            return candidate
    return None


def _load_runtime(root: Path, tenant_id: str) -> V2RuntimeContext | None:
    """加载租户 V2 运行时；无锁文件返回 None，篡改/越界/租户不匹配直接阻断。"""
    tenant_dir = _lock_tenant_dir(root, tenant_id)
    if tenant_dir is None:
        return None
    try:
        return load_v2_runtime_context(tenant_dir, allowed_root=root, expected_tenant_id=tenant_id)
    except (ValueError, TypeError):
        raise HTTPException(500, "V2.0 参数锁文件校验失败，拒绝静默降级") from None


def _load_lock_doc(root: Path, tenant_id: str) -> dict[str, Any] | None:
    """读取合法锁文件字典；无锁文件返回 None，篡改/越界/租户不匹配直接阻断。"""
    tenant_dir = _lock_tenant_dir(root, tenant_id)
    if tenant_dir is None:
        return None
    lock_doc = load_v2_config_or_none(tenant_dir, allowed_root=root)
    if lock_doc is None:
        raise HTTPException(500, "V2.0 参数锁文件存在但完整性校验失败，拒绝静默降级")
    lock_tid = str(lock_doc.get("tenant_id") or "").strip()
    if lock_tid != tenant_id:
        raise HTTPException(500, "V2.0 参数锁文件租户不匹配，拒绝加载")
    return lock_doc


def _compiled_from_lock(lock_doc: Mapping[str, Any]) -> CompiledConfig:
    entries_raw = lock_doc.get("effective_entries")
    entries: dict[str, dict[str, Any]] = {}
    if isinstance(entries_raw, Mapping):
        for key, val in entries_raw.items():
            if isinstance(val, Mapping):
                entries[str(key)] = dict(val)
    bits_raw = lock_doc.get("capability_bits")
    bits = {str(k): str(v) for k, v in bits_raw.items()} if isinstance(bits_raw, Mapping) else {}
    sf_raw = lock_doc.get("safety_floor_enabled")
    safety_ids = (
        tuple(str(x) for x in sf_raw) if isinstance(sf_raw, (list, tuple)) else SAFETY_FLOOR_IDS
    )
    return CompiledConfig(
        tenant_id=str(lock_doc.get("tenant_id") or ""),
        effective_entries=entries,
        capability_bits=bits,
        config_hash=str(lock_doc.get("config_hash") or ""),
        safety_floor_enabled=safety_ids,
    )


def build_v2_router(
    *,
    config_dir: Path | None = None,
    local_identity: tuple[str, str, str] | None = None,
) -> APIRouter:
    """构建 V2.0 工作台外壳与 /api/v2/* 路由器（全部在 viewer 自己的 RLS 会话内执行）。"""
    router = APIRouter()
    config_root = config_directory(config_dir)

    @router.get("/v2", response_class=HTMLResponse)
    def v2_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
    ) -> Response:
        if local and local_identity and not credentials:
            raise HTTPException(
                401, "输入本机工作台账号与口令", headers={"WWW-Authenticate": "Basic"}
            )
        viewer = try_resolve_viewer(request, demo, credentials, local_identity)
        if viewer is None and local_identity and not demo:
            raise HTTPException(
                401, "输入本机工作台账号与口令", headers={"WWW-Authenticate": "Basic"}
            )
        if needs_login_redirect(request, credentials, local_identity, demo=demo):
            return build_login_redirect(request, fallback_path="/v2")
        from shangmao.api.cockpit_assets import (
            COCKPIT_HTML_CACHE_HEADERS,
            inject_cockpit_asset_versions,
        )

        html = inject_agpl_footer((_STATIC_V2 / "index.html").read_text(encoding="utf-8"))
        html = inject_cockpit_asset_versions(html)
        return HTMLResponse(content=html, headers=COCKPIT_HTML_CACHE_HEADERS)

    @router.get("/api/v2/today-actions")
    def api_today_actions(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        as_of_date: date | None = None,
        daily_push_cap: int = MAX_DAILY_PUSH_CAP,
        include_all: bool = False,
        limit: int | None = Query(default=None, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        demo_role_focus: Literal["boss", "finance", "ops", "scm"] | None = Query(default=None),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="今日要办")
        # 仅演示模式允许切换演示岗位焦点；正式企业模式严格锁死服务端认证角色
        eff_viewer = (
            replace(viewer, role=demo_role_focus)
            if (viewer.is_demo and demo_role_focus)
            else viewer
        )
        eff_day = as_of_date or _today_shanghai()
        cap = min(max(daily_push_cap, 1), MAX_DAILY_PUSH_CAP)
        try:
            with rls_session(
                eff_viewer.tenant_id, eff_viewer.user_id, eff_viewer.role, engine=app_engine()
            ) as session:
                _lock_readonly_tx(session)
                runtime = _load_runtime(config_root, eff_viewer.tenant_id)
                if runtime is not None and not include_all:
                    cap = min(cap, runtime.daily_push_cap)
                report = get_role_home_today_todos(
                    session,
                    eff_viewer.tenant_id,
                    role=eff_viewer.role,
                    user_id=eff_viewer.user_id,
                    as_of_date=eff_day,
                    daily_push_cap=cap,
                    unlocked_capability_bits=(
                        runtime.unlocked_card_bits if runtime is not None else None
                    ),
                    include_all=include_all,
                    limit=limit,
                    offset=offset,
                )
        except (PermissionError, ValueError, LookupError) as exc:
            _raise_http(exc)
        payload: dict[str, Any] = dict(_json_safe(report))
        payload["v2_lock_applied"] = runtime is not None
        if eff_viewer.role not in FINANCE_ROLES:
            payload = sanitize_today_actions_for_non_finance(payload, eff_viewer.role)
        return payload

    @router.post("/api/v2/actions")
    def api_create_action(
        request: Request,
        credentials: LocalCredentials,
        body: CreateActionRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, STAFF_ROLE_SET)
        eff_day = body.as_of_date or _today_shanghai()
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                runtime = _load_runtime(config_root, viewer.tenant_id)
                record = create_action_from_signal(
                    session,
                    viewer.tenant_id,
                    signal_id=body.signal_id,
                    card_id=body.card_id,
                    selected_option=body.selected_option,
                    owner_user_id=body.owner_user_id,
                    due_date=body.due_date,
                    as_of_date=eff_day,
                    unlocked_capability_bits=(
                        runtime.unlocked_card_bits if runtime is not None else None
                    ),
                    owner_role_override=body.owner_role_override,
                    billing_customer_id=body.billing_customer_id,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        return dict(_json_safe(record))

    @router.post("/api/v2/actions/{action_id}/ack")
    def api_ack_action(
        request: Request,
        credentials: LocalCredentials,
        action_id: int,
        body: AckActionRequest | None = None,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, ALL_ROLES)
        eff_day = (body.as_of_date if body is not None else None) or _today_shanghai()
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                record = transition_action_status(
                    session,
                    viewer.tenant_id,
                    action_id=action_id,
                    new_status=ACK_TARGET_STATUS,
                    actor_user_id=viewer.user_id,
                    as_of_date=eff_day,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        return dict(_json_safe(record))

    @router.post("/api/v2/actions/{action_id}/ignore")
    def api_ignore_action(
        request: Request,
        credentials: LocalCredentials,
        action_id: int,
        body: IgnoreActionRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, ALL_ROLES)
        eff_day = body.as_of_date or _today_shanghai()
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                record = transition_action_status(
                    session,
                    viewer.tenant_id,
                    action_id=action_id,
                    new_status=IGNORE_TARGET_STATUS,
                    actor_user_id=viewer.user_id,
                    reason=body.reason,
                    as_of_date=eff_day,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        return dict(_json_safe(record))

    @router.post("/api/v2/actions/{action_id}/verify-close")
    def api_verify_close_action(
        request: Request,
        credentials: LocalCredentials,
        action_id: int,
        body: VerifyCloseActionRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, ALL_ROLES)
        eff_day = body.as_of_date or _today_shanghai()
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                result = verify_and_close_action(
                    session,
                    viewer.tenant_id,
                    action_id=action_id,
                    closed_by=viewer.user_id,
                    evidence=body.evidence,
                    as_of_date=eff_day,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        return dict(_json_safe(result))

    @router.get("/api/v2/gross-margin-waterfall")
    def api_gross_margin_waterfall(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        baseline_period: str = Query(min_length=1),
        current_period: str = Query(min_length=1),
        split_dimension: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, FINANCE_ROLES, label="L1 毛利瀑布")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                runtime = _load_runtime(config_root, viewer.tenant_id)
                dimension = split_dimension or (
                    runtime.waterfall_split_dimension
                    if runtime is not None
                    else _DEFAULT_SPLIT_DIMENSION
                )
                ratio_max = (
                    min(runtime.missing_cost_sales_ratio_max, _HARD_MAX_MISSING_COST_RATIO)
                    if runtime is not None
                    else _HARD_MAX_MISSING_COST_RATIO
                )
                report = compute_gross_margin_waterfall_db(
                    session,
                    viewer.tenant_id,
                    baseline_period=baseline_period,
                    current_period=current_period,
                    split_dimension=dimension,
                    max_missing_cost_sales_ratio=ratio_max,
                )
        except (PermissionError, ValueError, LookupError) as exc:
            _raise_http(exc)
        payload: dict[str, Any] = dict(report.to_internal_payload())
        payload["summary_text"] = render_waterfall_summary(report)
        payload["v2_lock_applied"] = runtime is not None
        return payload

    @router.get("/api/v2/finance/voucher-audit")
    def api_voucher_audit(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        period: str = Query(min_length=1),
        gross_profit_one_cents: int | None = None,
        voucher_no: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, FINANCE_ROLES, label="Wave 1 业财核验")
        if not _MONTH_RE.fullmatch(period):
            raise HTTPException(422, "period 必须为严格 YYYY-MM 格式（如 2026-06）")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                voucher_report = audit_voucher_conservation(
                    session, viewer.tenant_id, period=period, voucher_no=(voucher_no or None)
                )
                double_counting = (
                    audit_promo_subsidy_double_counting(
                        session, viewer.tenant_id, period, gross_profit_one_cents
                    )
                    if gross_profit_one_cents is not None
                    else None
                )
        except (PermissionError, ValueError, InvalidOperation) as exc:
            _raise_http(exc)
        return {
            "period": period,
            "voucher_conservation": _json_safe(voucher_report),
            "double_counting": _json_safe(double_counting),
        }

    @router.get("/api/v2/finance/self-funded-roi")
    def api_self_funded_roi(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        campaign_id: str = Query(min_length=1),
        campaign_period: str = Query(min_length=1),
        baseline_period: str = Query(min_length=1),
        t_plus_days: int = 3,
        as_of_date: date | None = None,
        product_ids: Annotated[list[int] | None, Query()] = None,
        customer_ids: Annotated[list[int] | None, Query()] = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, FINANCE_ROLES, label="Wave 1 业财核验")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                report = evaluate_self_funded_campaign_roi(
                    session,
                    viewer.tenant_id,
                    campaign_id=campaign_id,
                    campaign_period=campaign_period,
                    baseline_period=baseline_period,
                    t_plus_days=t_plus_days,
                    as_of_date=as_of_date,
                    product_ids=product_ids,
                    customer_ids=customer_ids,
                )
        except (PermissionError, ValueError, InvalidOperation) as exc:
            _raise_http(exc)
        payload = dict(_json_safe(report))
        payload["roi_status"] = report.roi_status
        payload["roi_pct"] = _json_safe(report.roi_pct)
        payload["missing_evidence"] = report.missing_evidence
        if report.benefit_cents is None:
            payload["review_uplift_gross_profit_cents"] = None
            payload["review_uplift_net_sales_cents"] = None
        payload["self_funded_net_investment_cents"] = report.investment_cents
        return payload

    @router.get("/api/v2/health/safety-floor")
    def api_safety_floor(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        as_of_date: date | None = None,
        limit: int | None = Query(default=None, ge=1, le=5000),
        invariant_id: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="资金安全带体检")
        norm_inv = (
            invariant_id.strip() if isinstance(invariant_id, str) and invariant_id.strip() else None
        )
        if norm_inv is not None and norm_inv not in _VALID_SAFETY_INVARIANT_IDS:
            raise HTTPException(
                422,
                f"invariant_id 不在资金安全带 6 项白名单内：{norm_inv!r}",
            )
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                raw_report = evaluate_safety_floor(
                    session, viewer.tenant_id, as_of_date=as_of_date or _today_shanghai()
                )
                report = sanitize_safety_floor_for_role(raw_report, viewer.role)
        except (PermissionError, ValueError, InvalidOperation) as exc:
            _raise_http(exc)
        # 在按岗位脱敏后再排序与分页，避免对 ops/scm 形成金额排序侧信道
        all_alerts = list(report.alerts)
        total_alerts = len(all_alerts)
        counts_by_invariant = dict(sorted(Counter(a.invariant_id for a in all_alerts).items()))
        critical_count = sum(1 for a in all_alerts if a.severity == "critical")
        warning_count = sum(1 for a in all_alerts if a.severity == "warning")
        matching = (
            [a for a in all_alerts if a.invariant_id == norm_inv]
            if norm_inv is not None
            else all_alerts
        )
        matching_sorted = sorted(matching, key=_safety_alert_sort_key)
        matching_count = len(matching_sorted)
        effective_limit = limit if limit is not None else 2000
        truncated = matching_count > effective_limit
        sliced = matching_sorted[:effective_limit]
        return {
            "as_of_date": report.as_of_date.isoformat(),
            "alerts": _json_safe(sliced),
            "disclosures": list(report.disclosures),
            "cannot_be_disabled": report.cannot_be_disabled,
            "total_alerts": total_alerts,
            "matching_alerts": matching_count,
            "returned_count": len(sliced),
            "truncated": truncated,
            "counts_by_invariant": counts_by_invariant,
            "critical_count": critical_count,
            "warning_count": warning_count,
        }

    @router.get("/api/v2/health/master-dirty")
    def api_master_dirty(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        as_of_date: date | None = None,
        limit: int | None = Query(default=None, ge=1, le=5000),
        check_id: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="主数据体检")
        norm_check = check_id.strip() if isinstance(check_id, str) and check_id.strip() else None
        if norm_check is not None and norm_check not in _VALID_DIRTY_CHECK_IDS:
            raise HTTPException(
                422,
                f"check_id 不在主数据 8 类白名单内：{norm_check!r}",
            )
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                report = sanitize_master_dirty_for_role(
                    scan_master_dirty_db(
                        session, viewer.tenant_id, as_of_date=as_of_date or _today_shanghai()
                    ),
                    viewer.role,
                )
        except (PermissionError, ValueError, InvalidOperation) as exc:
            _raise_http(exc)
        counts_by_check = dict(sorted(Counter(f.check_id for f in report.findings).items()))
        total_findings = len(report.findings)
        ranked_objs = (
            [f for f in report.todo_ranked if f.check_id == norm_check]
            if norm_check is not None
            else list(report.todo_ranked)
        )
        matching_count = len(ranked_objs)
        effective_limit = limit if limit is not None else 2000
        truncated = matching_count > effective_limit
        if truncated or limit is not None:
            ranked_objs = ranked_objs[:effective_limit]
            finding_objs = ranked_objs
        elif norm_check is not None:
            finding_objs = [f for f in report.findings if f.check_id == norm_check]
        else:
            finding_objs = list(report.findings)
        return {
            "findings": _json_safe(finding_objs),
            "blocking_count": report.blocking_count,
            "todo_ranked": _json_safe(ranked_objs),
            "disclosures": list(report.disclosures),
            "unconfirmed_checks": list(report.unconfirmed_checks),
            "data_complete": report.data_complete,
            "total_findings": total_findings,
            "matching_findings": matching_count,
            "returned_count": len(ranked_objs),
            "truncated": truncated,
            "counts_by_check": counts_by_check,
        }

    @router.get("/api/v2/config/explanation")
    def api_config_explanation(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="生效参数解释单")
        lock_doc = _load_lock_doc(config_root, viewer.tenant_id)
        if lock_doc is None:
            return {"configured": False, "role": viewer.role, "markdown": _NO_LOCK_MARKDOWN}
        compiled = _compiled_from_lock(lock_doc)
        markdown = render_explanation_sheet(compiled, viewer.role)
        payload: dict[str, Any] = {
            "configured": True,
            "role": viewer.role,
            "config_hash": compiled.config_hash,
            "markdown": markdown,
        }
        if viewer.role == "sales" and (
            _SALES_MD_SENSITIVE_RE.search(markdown) or contains_sensitive_sales_keys(payload)
        ):
            payload = dict(_strip_sensitive_keys(payload))
            payload["markdown"] = _SALES_REDACTED_MARKDOWN
        return payload

    @router.get("/api/v2/health/expiry-clearance")
    def api_expiry_clearance(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        as_of_date: date | None = None,
        tier: str | None = None,
        limit: int | None = Query(default=None, ge=1, le=2000),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="临期分级与清库测算")
        norm_tier = tier.strip() if isinstance(tier, str) and tier.strip() else None
        if norm_tier is not None and norm_tier not in _VALID_EXPIRY_TIERS:
            raise HTTPException(422, f"tier 不在允许枚举 {sorted(_VALID_EXPIRY_TIERS)} 内")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                runtime = _load_runtime(config_root, viewer.tenant_id)
                report = evaluate_expiry_clearance(
                    session,
                    viewer.tenant_id,
                    as_of_date=as_of_date or _today_shanghai(),
                    rule=(runtime.expiry_tier_rule if runtime is not None else None),
                    discount_assumptions=(
                        runtime.clearance_discount_assumptions if runtime is not None else None
                    ),
                )
        except (PermissionError, ValueError, InvalidOperation) as exc:
            _raise_http(exc)
        batches = list(report.sellable_near_expiry)
        if norm_tier is not None:
            batches = [b for b in batches if b.tier == norm_tier]
        matching = len(batches)
        truncated = limit is not None and matching > limit
        sliced = batches[:limit] if limit is not None else batches
        payload: dict[str, Any] = dict(_json_safe(report))
        payload["sellable_near_expiry"] = _json_safe(sliced)
        payload["total_sellable_batches"] = len(report.sellable_near_expiry)
        payload["matching_batches"] = matching
        payload["returned_count"] = len(sliced)
        payload["truncated"] = truncated
        if ROLE_FORBIDDEN_KEY_FRAGMENTS.get(viewer.role, SENSITIVE_SALES_KEY_FRAGMENTS):
            payload = dict(_strip_forbidden_keys_for_role(payload, viewer.role))
        return payload

    @router.get("/api/v2/finance/inversion-wave2")
    def api_inversion_wave2(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        period: str = Query(min_length=7, max_length=7),
        review_threshold: str | None = None,
        limit: int = Query(default=100, ge=1, le=2000),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, FINANCE_ROLES, label="Wave 2 三级倒挂监控")
        if not _MONTH_RE.fullmatch(period):
            raise HTTPException(422, "period 必须为严格 YYYY-MM 格式")
        thresh: Decimal | None = None
        if review_threshold is not None and review_threshold.strip():
            try:
                thresh = _parse_finite_decimal(review_threshold, "review_threshold")
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                runtime = _load_runtime(config_root, viewer.tenant_id)
                eff_thresh = (
                    thresh
                    if thresh is not None
                    else (runtime.inversion_review_threshold if runtime is not None else None)
                )
                report = scan_three_level_inversions_db(
                    session,
                    viewer.tenant_id,
                    period=period,
                    review_threshold=eff_thresh,
                    limit=limit,
                )
        except (PermissionError, ValueError, InvalidOperation) as exc:
            _raise_http(exc)
        return dict(_json_safe(report))

    @router.post("/api/v2/finance/rebate-tiers/evaluate")
    def api_rebate_tiers_eval(
        request: Request,
        credentials: LocalCredentials,
        body: RebateTierEvalRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_readonly_post(request, viewer, FINANCE_ROLES, label="品牌返利坎级三本账")
        eff_day = body.as_of_date or _today_shanghai()
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                runtime = _load_runtime(config_root, viewer.tenant_id)
                default_gap = runtime.rebate_tier_alert_gap_ratio if runtime is not None else None
                protocols: list[BrandRebateProtocol] = []
                for p in body.protocols:
                    steps = tuple(
                        RebateTierStep(
                            threshold_cents=st.threshold_cents,
                            rate=_parse_finite_decimal(st.rate, "rate"),
                        )
                        for st in p.tiers
                    )
                    agr = (
                        _parse_finite_decimal(p.alert_gap_ratio, "alert_gap_ratio")
                        if p.alert_gap_ratio is not None and p.alert_gap_ratio.strip()
                        else default_gap
                    )
                    protocols.append(
                        BrandRebateProtocol(
                            brand=p.brand,
                            period=p.period,
                            written_protocol_ref=p.written_protocol_ref,
                            valid_from=p.valid_from,
                            valid_to=p.valid_to,
                            tier_mode=p.tier_mode,
                            protocol_basis=p.protocol_basis,
                            tiers=steps,
                            max_local_sell_through_days=p.max_local_sell_through_days,
                            alert_gap_ratio=agr,
                        )
                    )
                ranked = evaluate_brand_rebate_tiers_db(
                    session,
                    viewer.tenant_id,
                    protocols=protocols,
                    as_of_date=eff_day,
                    near_expiry_days=body.near_expiry_days,
                )
        except (PermissionError, ValueError, InvalidOperation) as exc:
            _raise_http(exc)
        return {
            "as_of_date": eff_day.isoformat(),
            "accrued_only": True,
            "ranked_results": _json_safe(ranked),
        }

    @router.post("/api/v2/sandbox/whatif")
    def api_whatif_sandbox(
        request: Request,
        credentials: LocalCredentials,
        body: WhatIfSandboxRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_readonly_post(
            request, viewer, SANDBOX_ALLOWED_ROLES, label="历史账套 What-If 只读试算沙盘"
        )
        if not _MONTH_RE.fullmatch(body.period):
            raise HTTPException(422, "period 必须为严格 YYYY-MM 格式")
        try:
            g_ratio = _parse_finite_decimal(body.free_gift_ratio, "free_gift_ratio")
            levers = WhatIfLevers(
                price_change_bps=body.price_change_bps,
                free_gift_ratio=g_ratio,
                extra_promo_fee_cents=body.extra_promo_fee_cents,
                commission_delta_bps=body.commission_delta_bps,
                volume_grid_bps=body.volume_grid_bps,
            )
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                runtime = _load_runtime(config_root, viewer.tenant_id)
                ratio_max = (
                    min(runtime.missing_cost_sales_ratio_max, _HARD_MAX_MISSING_COST_RATIO)
                    if runtime is not None
                    else _HARD_MAX_MISSING_COST_RATIO
                )
                report = run_historical_whatif_sandbox(
                    session,
                    viewer.tenant_id,
                    period=body.period,
                    levers=levers,
                    brand_or_category=body.brand_or_category,
                    max_missing_cost_ratio=ratio_max,
                )
        except (PermissionError, ValueError, InvalidOperation) as exc:
            _raise_http(exc)
        return dict(_json_safe(report))

    @router.get("/api/v2/shadow-acceptance")
    def api_shadow_acceptance(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        period: str = Query(min_length=7, max_length=7),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, FINANCE_ROLES, label="影子运行月度验收")
        if not _MONTH_RE.fullmatch(period):
            raise HTTPException(422, "period 必须为严格 YYYY-MM 格式")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                report = evaluate_shadow_run_acceptance_db(session, viewer.tenant_id, period=period)
        except (PermissionError, ValueError, InvalidOperation) as exc:
            _raise_http(exc)
        return dict(_json_safe(report))

    @router.post("/api/v2/config/lint-preview")
    def api_config_lint_preview(
        request: Request,
        credentials: LocalCredentials,
        body: ConfigLintPreviewRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_readonly_post(request, viewer, FINANCE_ROLES, label="V2.0 参数配置只读预演")
        eff_day = body.as_of_date or _today_shanghai()
        cands = [
            ConfigCandidate(
                key=c.key,
                value=c.value,
                layer=c.layer,
                source=c.source,
                signoff_owner=c.signoff_owner,
                evidence_ref=c.evidence_ref,
            )
            for c in body.candidates
        ]
        preview_disc = (
            "本预演采用请求附带凭据列表做纯内存编译校验（未写盘生效），"
            "正式签认锁文件必须经离线审批并走 smb v2 compile-config 落盘"
        )
        try:
            compiled = compile_config(
                viewer.tenant_id,
                cands,
                available_evidence_refs=(
                    frozenset(body.available_evidence_refs)
                    if body.available_evidence_refs
                    else None
                ),
                allowed_signoff_owners=(
                    frozenset(body.allowed_signoff_owners) if body.allowed_signoff_owners else None
                ),
                as_of_date=eff_day,
            )
        except ConfigLintError as exc:
            return {
                "valid": False,
                "dry_run_only": True,
                "self_attested_preview_only": True,
                "disclosure": preview_disc,
                "violations": [
                    {"rule_id": v.rule_id, "key": v.key, "message": v.message}
                    for v in exc.violations
                ],
            }
        except ValueError as exc:
            _raise_http(exc)
        return {
            "valid": True,
            "dry_run_only": True,
            "self_attested_preview_only": True,
            "disclosure": preview_disc,
            "config_hash": compiled.config_hash,
            "explanation_markdown": render_explanation_sheet(compiled, viewer.role),
            "capability_bits": dict(compiled.capability_bits),
            "violations": [],
        }

    @router.get("/api/v2/diagnosis/skills")
    def api_diagnosis_skills(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="查询可复用机制诊断技能列表")
        specs = list_registered_skills()
        return {
            "read_only": True,
            "auto_writeback_allowed": False,
            "skills": [s.to_summary_dict() for s in specs],
        }

    @router.get("/api/v2/diagnosis/local-model-status")
    def api_diagnosis_local_model_status(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="查询本机端侧增长诊断模型状态")
        _cli, bundle, reason = load_local_diag_client(config_dir)
        active = bool(bundle is not None and bundle.tabular_json_path is not None)
        return {
            "read_only": True,
            "zero_cloud_egress": True,
            "execution_mode": "in_process_pure_local_zero_cloud",
            "installed": bundle is not None,
            "active_in_process": active,
            "model_id": bundle.model_id if bundle is not None else None,
            "model_version": bundle.model_version if bundle is not None else None,
            "bundle_format": bundle.bundle_format if bundle is not None else None,
            "deployment_scope": bundle.deployment_scope if bundle is not None else None,
            "fallback_mode": "deterministic_rules_100pct",
            "fallback_reason": reason,
        }

    @router.get("/api/v2/catalog/gtin-status")
    def api_catalog_gtin_status(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.gtin_catalog import inspect_gtin_catalog

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="查询本机快消69码标品词典状态")
        return inspect_gtin_catalog(config_dir).to_public_dict()

    @router.get("/api/v2/catalog/gtin-search")
    def api_catalog_gtin_search(
        request: Request,
        credentials: LocalCredentials,
        q: str = Query(default="", max_length=120),
        limit: int = Query(default=10, ge=1, le=50),
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.gtin_catalog import search_gtin_catalog

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="检索本机快消69码标品词典")
        return search_gtin_catalog(q, limit=limit, config_dir=config_dir)

    @router.get("/api/v2/catalog/gtin/{gtin}")
    def api_catalog_gtin_lookup(
        gtin: str,
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.gtin_catalog import lookup_gtin

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="按条码查询本机快消69码标品词典")
        return lookup_gtin(gtin, config_dir).to_dict()

    @router.post("/api/v2/diagnosis/mechanism")
    def api_diagnosis_mechanism(
        request: Request,
        credentials: LocalCredentials,
        body: MechanismDiagnosisRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_readonly_post(request, viewer, ALL_ROLES, label="按机制找连接只读经营诊断")
        extra_reg = (
            parse_identity_registry(body.extra_identity_registry)
            if body.extra_identity_registry is not None
            else None
        )
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                report = diagnose_case_from_db(
                    session,
                    viewer.tenant_id,
                    case_id=body.case_id,
                    store_canonical_key=body.store_canonical_key,
                    canonical_sku=body.canonical_sku,
                    channel=body.channel,
                    window_start=body.window_start,
                    window_end=body.window_end,
                    role=viewer.role,
                    pack_key=body.pack_key,
                    channel_pattern=body.channel_pattern,
                    terminal_observations=body.terminal_observations,
                    extra_identity_registry=extra_reg,
                    terminal_data_authenticity=body.terminal_data_authenticity,
                )
        except (PermissionError, ValueError, LookupError, InvalidOperation) as exc:
            _raise_http(exc)
        return render_report_for_role(report, viewer.role)

    @router.get("/api/v2/diagnosis/benchmark")
    def api_diagnosis_benchmark(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="机制诊断同批样例对照评测")
        return run_diagnosis_benchmark().to_dict()

    @router.post("/api/v2/diagnosis/growth")
    def api_diagnosis_growth(
        request: Request,
        credentials: LocalCredentials,
        body: GrowthDiagnosisRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        allowed_roles = (
            STAFF_ROLE_SET
            if body.skill_id
            in ("credit_fueled_growth_or_stuffing", "sales_org_incentive_supply_diag")
            else ALL_ROLES
        )
        _require_v2_readonly_post(request, viewer, allowed_roles, label="ERP原生增长机制只读诊断")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                if body.skill_id == "sellable_not_sold_whitespace":
                    if not (body.canonical_sku and body.window_start and body.window_end):
                        raise HTTPException(
                            422,
                            "sellable_not_sold_whitespace 必填 "
                            "canonical_sku/window_start/window_end",
                        )
                    report = diagnose_whitespace_from_db(
                        session,
                        viewer.tenant_id,
                        case_id=body.case_id,
                        store_canonical_key=body.store_canonical_key,
                        canonical_sku=body.canonical_sku,
                        window_start=body.window_start,
                        window_end=body.window_end,
                        role=viewer.role,
                        credit_limit_cents=body.credit_limit_cents,
                        business_posture=body.business_posture,
                    )
                elif body.skill_id == "apparent_churn_hidden_blocker":
                    aod = body.as_of_date or _today_shanghai()
                    report = diagnose_hidden_churn_from_db(
                        session,
                        viewer.tenant_id,
                        case_id=body.case_id,
                        store_canonical_key=body.store_canonical_key,
                        as_of_date=aod,
                        role=viewer.role,
                        lookback_days=body.lookback_days,
                        credit_limit_cents=body.credit_limit_cents,
                        business_posture=body.business_posture,
                        config_dir=config_dir,
                    )
                elif body.skill_id == "sales_org_incentive_supply_diag":
                    aod = body.as_of_date or _today_shanghai()
                    report = diagnose_people_supply_from_db(
                        session,
                        viewer.tenant_id,
                        case_id=body.case_id,
                        store_canonical_key=body.store_canonical_key,
                        as_of_date=aod,
                        role=viewer.role,
                        credit_limit_cents=body.credit_limit_cents,
                        business_posture=body.business_posture,
                    )
                else:
                    if not (
                        body.baseline_start
                        and body.baseline_end
                        and body.window_start
                        and body.window_end
                    ):
                        raise HTTPException(
                            422,
                            "credit_fueled_growth_or_stuffing 必填 baseline_start/baseline_end/"
                            "window_start/window_end",
                        )
                    report = diagnose_credit_stuffing_from_db(
                        session,
                        viewer.tenant_id,
                        case_id=body.case_id,
                        store_canonical_key=body.store_canonical_key,
                        baseline_start=body.baseline_start,
                        baseline_end=body.baseline_end,
                        current_start=body.window_start,
                        current_end=body.window_end,
                        role=viewer.role,
                        business_posture=body.business_posture,
                    )
        except (PermissionError, ValueError, LookupError, InvalidOperation) as exc:
            _raise_http(exc)
        rendered = render_report_for_role(report, viewer.role)
        if body.record_snapshot and not viewer.is_demo and not viewer.read_only_token:
            obs_d = body.as_of_date or body.window_end or _today_shanghai()
            try:
                with rls_session(
                    viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
                ) as wr_s:
                    snap_meta = record_diagnosis_snapshot_db(
                        wr_s,
                        viewer.tenant_id,
                        report,
                        observation_date=obs_d,
                        created_by=viewer.user_id,
                        created_by_role=viewer.role,
                    )
                rendered["recorded_snapshot"] = snap_meta
            except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
                _raise_http(exc)
        return rendered

    @router.post("/api/v2/diagnosis/meta-think")
    def api_diagnosis_meta_think(
        request: Request,
        credentials: LocalCredentials,
        body: MetaThinkingRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_readonly_post(
            request, viewer, ALL_ROLES, label="四层增长元思考六维排噪只读诊断"
        )
        aod = body.as_of_date or _today_shanghai()
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                result = run_meta_thinking_diagnosis_from_db(
                    session,
                    viewer.tenant_id,
                    query=body.query,
                    store_canonical_key=body.store_canonical_key,
                    as_of_date=aod,
                    role=viewer.role,
                    case_id=body.case_id,
                    canonical_sku=body.canonical_sku,
                    window_start=body.window_start,
                    window_end=body.window_end,
                    baseline_start=body.baseline_start,
                    baseline_end=body.baseline_end,
                    lookback_days=body.lookback_days,
                    credit_limit_cents=body.credit_limit_cents,
                    business_posture=body.business_posture,
                    max_skills=body.max_skills,
                    config_dir=config_dir,
                )
        except (PermissionError, ValueError, LookupError, InvalidOperation) as exc:
            _raise_http(exc)
        return result.to_dict()

    @router.get("/api/v2/diagnosis/flywheel-demo")
    def api_diagnosis_flywheel_demo(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="增长机制自优化飞轮流程演示")
        return run_flywheel_demo()

    @router.get("/api/v2/diagnosis/candidate-proposals")
    def api_diagnosis_candidate_proposals(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="查看多店实证候选算法提案与门禁状态")
        reg = load_candidate_algorithm_proposals()
        pack = build_candidate_learning_pack_from_proposals(reg)
        return {
            "read_only": True,
            "auto_applied": False,
            "production_defaults_modified": False,
            "registry": reg.to_dict(),
            "candidate_learning_pack": pack.to_dict(),
        }

    @router.post("/api/v2/eval/rolling-backtest")
    def api_eval_rolling_backtest(
        request: Request,
        credentials: LocalCredentials,
        body: RollingBacktestRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_readonly_post(
            request, viewer, BACKTEST_ALLOWED_ROLES, label="ERP 历史时间切分滚动回测"
        )
        try:
            cost_ratio = _parse_finite_decimal(
                body.max_missing_cost_ratio, "max_missing_cost_ratio"
            )
            if cost_ratio < Decimal("0") or cost_ratio > Decimal("1"):
                raise ValueError("max_missing_cost_ratio 必须在 [0, 1] 之间")
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
                statement_timeout_ms=30_000,
                idle_in_transaction_timeout_ms=90_000,
            ) as session:
                _lock_readonly_tx(session)
                report = run_erp_rolling_backtest_db(
                    session,
                    viewer.tenant_id,
                    history_start=body.history_start,
                    history_end=body.history_end,
                    train_window_days=body.train_window_days,
                    horizon_days=body.horizon_days,
                    embargo_days=body.embargo_days,
                    top_k=body.top_k,
                    min_folds=body.min_folds,
                    min_samples=body.min_samples,
                    metric_scope=body.metric_scope,
                    max_missing_cost_ratio=cost_ratio,
                    require_return_coverage=body.require_return_coverage,
                    data_authenticity="simulated" if demo else "erp_live_readonly",
                )
        except (PermissionError, ValueError, LookupError, InvalidOperation) as exc:
            _raise_http(exc)

        reg = load_candidate_algorithm_proposals()
        pack = build_candidate_learning_pack_from_proposals(reg)
        bt_bridge = build_backtest_report_from_erp_rolling(
            report,
            candidate_strategy_id=body.candidate_strategy_id,
            min_samples=body.min_samples,
        )
        gate_preview = evaluate_promotion_gate(
            pack,
            backtest_report=bt_bridge,
        )
        payload = report.to_dict()
        payload["flywheel_backtest_bridge"] = bt_bridge.to_dict()
        payload["promotion_gate_preview"] = gate_preview.to_dict()
        return payload

    # ── 阶段 4：持续回测自学习飞轮持久化、老板每周进化签认卡与一键回滚 ──────────

    @router.post("/api/v2/diagnosis/feedback")
    def api_diagnosis_submit_feedback(
        request: Request,
        credentials: LocalCredentials,
        body: DiagnosisFeedbackRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, ALL_ROLES)
        fb_date = body.feedback_date or _today_shanghai()
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                return submit_diagnosis_feedback_db(
                    session,
                    viewer.tenant_id,
                    snapshot_id=body.snapshot_id,
                    actor_id=viewer.user_id,
                    actor_role=viewer.role,
                    decision=body.decision,
                    feedback_date=fb_date,
                    actual_fault_stage=body.actual_fault_stage,
                    actual_reason=body.actual_reason,
                    feedback_id=body.feedback_id,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)

    @router.post("/api/v2/diagnosis/flywheel/run-cycle")
    def api_diagnosis_flywheel_run_cycle(
        request: Request,
        credentials: LocalCredentials,
        body: FlywheelCycleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, FLYWHEEL_STAFF_ROLES)
        aod = body.as_of_date or _today_shanghai()
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                return run_flywheel_learning_cycle_db(
                    session,
                    viewer.tenant_id,
                    as_of_date=aod,
                    role=viewer.role,
                    triggered_by="manual",
                    min_feedback_samples=body.min_feedback_samples,
                    min_erp_stores=body.min_erp_stores,
                    min_incubation_cluster=body.min_incubation_cluster,
                    erp_horizon_days=body.erp_horizon_days,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)

    @router.get("/api/v2/diagnosis/evolution-card")
    def api_diagnosis_evolution_card(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, FLYWHEEL_STAFF_ROLES, label="查看老板每周进化签认卡")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                return build_boss_evolution_card_db(session, viewer.tenant_id, role=viewer.role)
        except (PermissionError, ValueError, LookupError) as exc:
            _raise_http(exc)

    @router.post("/api/v2/diagnosis/proposals/{proposal_id}/approve")
    def api_diagnosis_approve_proposal(
        proposal_id: str,
        request: Request,
        credentials: LocalCredentials,
        body: ProposalDecisionRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, BOSS_APPROVAL_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                return approve_learning_proposal_db(
                    session,
                    viewer.tenant_id,
                    proposal_id,
                    approved_by=viewer.user_id,
                    role=viewer.role,
                    decision_note=body.decision_note,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)

    @router.post("/api/v2/diagnosis/proposals/{proposal_id}/reject")
    def api_diagnosis_reject_proposal(
        proposal_id: str,
        request: Request,
        credentials: LocalCredentials,
        body: ProposalDecisionRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, BOSS_APPROVAL_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                return reject_learning_proposal_db(
                    session,
                    viewer.tenant_id,
                    proposal_id,
                    actor_id=viewer.user_id,
                    role=viewer.role,
                    decision_note=body.decision_note,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)

    @router.post("/api/v2/diagnosis/policies/{skill_id}/rollback")
    def api_diagnosis_rollback_policy(
        skill_id: str,
        request: Request,
        credentials: LocalCredentials,
        body: PolicyRollbackRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, BOSS_APPROVAL_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                return rollback_skill_policy_db(
                    session,
                    viewer.tenant_id,
                    skill_id,
                    actor_id=viewer.user_id,
                    role=viewer.role,
                    reason=body.reason,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)

    @router.get("/api/v2/diagnosis/kb-sync-pack")
    def api_diagnosis_kb_sync_pack(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, BOSS_APPROVAL_ROLES, label="导出脱敏知识库回流同步包")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                return export_desensitized_kb_sync_pack_db(
                    session,
                    viewer.tenant_id,
                    role=viewer.role,
                    mark_exported=False,
                    config_dir=config_directory(),
                )
        except (PermissionError, ValueError, LookupError) as exc:
            _raise_http(exc)

    @router.get("/api/v2/diagnosis/kb-feedback-pack/preview")
    def api_diagnosis_kb_feedback_preview(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, BOSS_APPROVAL_ROLES, label="预览 v3.0.0 脱敏知识库回流包")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                return preview_v3_feedback_pack_db(
                    session,
                    viewer.tenant_id,
                    role=viewer.role,
                    config_dir=config_directory(),
                    instance_secret=resolve_instance_secret(),
                )
        except (PermissionError, ValueError, LookupError) as exc:
            _raise_http(exc)

    @router.post("/api/v2/diagnosis/kb-feedback-pack/export")
    def api_diagnosis_kb_feedback_export(
        request: Request,
        credentials: LocalCredentials,
        body: KbFeedbackV3ExportRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, BOSS_APPROVAL_ROLES)
        try:
            with rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                return export_v3_feedback_pack_db(
                    session,
                    viewer.tenant_id,
                    role=viewer.role,
                    actor_id=viewer.user_id,
                    config_dir=config_directory(),
                    instance_secret=resolve_instance_secret(),
                    preview_sha256=body.preview_sha256,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)

    # ── 角色本体与公司价值判断知识库（Option A）─────────────────────────────
    @router.get("/api/v2/roles/ontologies")
    def api_list_role_ontologies(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        primary_only: bool = False,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="查看角色本体定义")
        ontologies = list_visible_role_ontologies(viewer.role, primary_only=primary_only)
        response.headers["Cache-Control"] = "no-store"
        return {
            "viewer_role": viewer.role,
            "is_demo": viewer.is_demo,
            "can_switch_lens": viewer.role in BOSS_WRITE_ROLES or viewer.is_demo,
            "can_manage_judgment_kb": (viewer.role in BOSS_WRITE_ROLES) and not viewer.is_demo,
            "roles": [ont.to_dict() for ont in ontologies],
        }

    @router.get("/api/v2/judgment-kb/rules")
    def api_list_judgment_rules(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        domain: str | None = None,
        include_inactive: bool = False,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="查看公司价值判断知识库")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                rules = list_judgment_rules(
                    session,
                    viewer.tenant_id,
                    viewer.role,
                    domain=domain,
                    include_inactive=include_inactive,
                    limit=80,
                )
        except (PermissionError, ValueError, LookupError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {
            "viewer_role": viewer.role,
            "is_demo": viewer.is_demo,
            "can_write": (viewer.role in BOSS_WRITE_ROLES) and not viewer.is_demo,
            "domains": DOMAIN_LABELS,
            "visibility_tiers": VISIBILITY_LABELS,
            "authority_levels": AUTHORITY_LABELS,
            "rules": [r.to_dict() for r in rules],
        }

    @router.post("/api/v2/judgment-kb/rules")
    def api_upsert_judgment_rule(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: JudgmentRuleUpsertRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, BOSS_WRITE_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                saved = upsert_judgment_rule(
                    session,
                    viewer.tenant_id,
                    actor_user_id=viewer.user_id,
                    actor_role=viewer.role,
                    rule_code=body.rule_code,
                    domain=body.domain,
                    title=body.title,
                    rule_statement=body.rule_statement,
                    visibility_tier=body.visibility_tier,
                    allowed_roles=body.allowed_roles,
                    authority_level=body.authority_level,
                    scope_type=body.scope_type,
                    scope_value=body.scope_value,
                    target_intents=body.target_intents,
                    params=body.params,
                    counter_example=body.counter_example,
                    source_origin=body.source_origin,
                    source_ref=body.source_ref,
                    status=body.status,
                    valid_from=body.valid_from,
                    valid_to=body.valid_to,
                    review_by_date=body.review_by_date,
                    reason=body.reason,
                )
                with contextlib.suppress(Exception), session.begin_nested():
                    _cloud_advisor.invalidate_cloud_advisor_cache(
                        session, tenant_id=viewer.tenant_id
                    )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {"rule": saved.to_dict()}

    @router.post("/api/v2/judgment-kb/rules/{rule_code}/archive")
    def api_archive_judgment_rule(
        rule_code: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: JudgmentRuleArchiveRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, BOSS_WRITE_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                saved = archive_judgment_rule(
                    session,
                    viewer.tenant_id,
                    rule_code,
                    actor_user_id=viewer.user_id,
                    actor_role=viewer.role,
                    reason=body.reason,
                )
                with contextlib.suppress(Exception), session.begin_nested():
                    _cloud_advisor.invalidate_cloud_advisor_cache(
                        session, tenant_id=viewer.tenant_id
                    )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {"rule": saved.to_dict()}

    @router.get("/api/v2/judgment-kb/rules/{rule_code}/revisions")
    def api_list_judgment_revisions(
        rule_code: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, REVISION_READ_ROLES, label="查看公司判断规则修订历史")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                revs = list_judgment_revisions(session, viewer.tenant_id, rule_code, viewer.role)
        except (PermissionError, ValueError, LookupError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {"rule_code": rule_code.strip().upper(), "revisions": [r.to_dict() for r in revs]}

    @router.post("/api/v2/judgment-kb/rules/{rule_code}/rollback")
    def api_rollback_judgment_rule(
        rule_code: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: JudgmentRuleRollbackRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, BOSS_WRITE_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                saved = rollback_judgment_rule(
                    session,
                    viewer.tenant_id,
                    rule_code,
                    target_version=body.target_version,
                    actor_user_id=viewer.user_id,
                    actor_role=viewer.role,
                    reason=body.reason,
                )
                with contextlib.suppress(Exception), session.begin_nested():
                    _cloud_advisor.invalidate_cloud_advisor_cache(
                        session, tenant_id=viewer.tenant_id
                    )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {"rule": saved.to_dict()}

    # ── 三本体 L1 首日三张确认卡与单轨事件确认闭环（零新建重型独立后台）─────────
    _ONT_OPS_WRITE_ROLES = frozenset({"boss", "admin", "ops"})

    @router.get("/api/v2/ontology/l1-cards")
    def api_ontology_l1_cards(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        as_of_date: date | None = None,
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.discovery_probes import build_l1_onboarding_cards

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="查看组织与流程三本体首日确认卡")
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                payload = build_l1_onboarding_cards(
                    session,
                    viewer.tenant_id,
                    viewer_role=viewer.role,
                    as_of_date=as_of_date,
                )
        except (PermissionError, ValueError, LookupError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        payload["viewer_role"] = viewer.role
        payload["is_demo"] = viewer.is_demo
        payload["can_write_exceptions"] = (viewer.role in BOSS_WRITE_ROLES) and not viewer.is_demo
        payload["can_write_org"] = (viewer.role in _ONT_OPS_WRITE_ROLES) and not viewer.is_demo
        return payload

    @router.post("/api/v2/ontology/actions/preview")
    def api_ontology_action_preview(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: OntologyActionPreviewRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.action_registry import preview_ontology_action

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_readonly_post(
            request, viewer, STAFF_ROLE_SET, label="三本体写动作影响面只读干跑预演"
        )
        try:
            with http_readonly_rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
            ) as session:
                _lock_readonly_tx(session)
                preview = preview_ontology_action(
                    session,
                    viewer,
                    body.action_type,
                    body.payload,
                    as_of_date=body.as_of_date or _today_shanghai(),
                )
        except (PermissionError, ValueError, LookupError, KeyError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return preview.to_dict()

    @router.post("/api/v2/ontology/exceptions")
    def api_ontology_upsert_exception(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: OntologyExceptionUpsertRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.action_registry import PreviewStaleError, execute_ontology_action

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, BOSS_WRITE_ROLES)
        today_d = _today_shanghai()
        if body.valid_from and body.review_by_date and body.review_by_date < body.valid_from:
            raise HTTPException(status_code=422, detail="复核日期 review_by_date 不得早于生效日期")
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                stored, extra = execute_ontology_action(
                    session,
                    viewer,
                    "UPSERT_PROCESS_EXCEPTION",
                    body.model_dump(mode="json", exclude={"preview_token"}),
                    as_of_date=today_d,
                    preview_token=body.preview_token,
                )
        except PreviewStaleError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {
            "event_id": stored.event.event_id,
            "seq": stored.seq,
            **extra,
        }

    @router.post("/api/v2/ontology/exceptions/{exception_id}/revoke")
    def api_ontology_revoke_exception(
        exception_id: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: OntologyRevokeExceptionRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.action_registry import revoke_process_exception

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, BOSS_WRITE_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                stored = revoke_process_exception(session, viewer, exception_id, reason=body.reason)
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {
            "event_id": stored.event.event_id,
            "seq": stored.seq,
            "exception_id": exception_id,
            "status": "revoked",
        }

    @router.post("/api/v2/ontology/rep-scope/grant")
    def api_ontology_grant_rep_scope(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: OntologyGrantRepScopeRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.action_registry import PreviewStaleError, execute_ontology_action

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, _ONT_OPS_WRITE_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                stored, extra = execute_ontology_action(
                    session,
                    viewer,
                    "GRANT_REP_SCOPE",
                    body.model_dump(mode="json", exclude={"preview_token"}),
                    as_of_date=_today_shanghai(),
                    preview_token=body.preview_token,
                )
        except PreviewStaleError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {
            "event_id": stored.event.event_id,
            "seq": stored.seq,
            **extra,
        }

    @router.post("/api/v2/ontology/rep-scope/revoke")
    def api_ontology_revoke_rep_scope(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: OntologyRevokeRepScopeRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.action_registry import revoke_rep_scope

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, _ONT_OPS_WRITE_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                stored = revoke_rep_scope(
                    session,
                    viewer,
                    grant_event_id=body.grant_event_id,
                    customer_id=body.customer_id,
                    rep_user_id=body.rep_user_id,
                    product_line_id=body.product_line_id,
                    valid_to=body.valid_to,
                    reason=body.reason,
                )
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {
            "event_id": stored.event.event_id,
            "seq": stored.seq,
            "revoked": True,
        }

    @router.post("/api/v2/ontology/candidates/reject")
    def api_ontology_reject_candidate(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: OntologyRejectCandidateRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        from datetime import datetime, timezone

        from shangmao.ontology.discovery_probes import ownership_drift_fingerprint
        from shangmao.ontology.event_log import OntologyEvent
        from shangmao.ontology.event_store import append_and_apply_event

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        # 永久静音归属漂移告警仅允许老板/管理员拍板，且由服务端重算指纹防客户端伪造
        _require_v2_action_write(request, viewer, BOSS_WRITE_ROLES)
        from_nk = body.from_natural_key.strip()
        to_nk = body.to_natural_key.strip()
        if body.link_type == "OWNERSHIP_DRIFT":
            rep_id = to_nk[4:] if to_nk.startswith("rep:") else to_nk
            fp = ownership_drift_fingerprint(from_nk, rep_id)
        else:
            fp = str(body.fingerprint or "").strip()
            if len(fp) < 16:
                raise HTTPException(status_code=422, detail="缺少合法候选指纹 fingerprint")
        ev = OntologyEvent(
            tenant_id=viewer.tenant_id,
            event_type="REJECT_CANDIDATE",
            occurred_at=datetime.now(timezone.utc).isoformat(),
            actor=viewer.user_id,
            evidence_ref=f"v2_reject:{viewer.role}",
            payload={
                "fingerprint": fp,
                "link_type": body.link_type,
                "from_natural_key": from_nk,
                "to_natural_key": to_nk,
                "reason": body.reason.strip(),
            },
        )
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                stored = append_and_apply_event(session, ev)
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {
            "event_id": stored.event.event_id,
            "seq": stored.seq,
            "fingerprint": fp,
            "rejected": True,
        }

    @router.post("/api/v2/ontology/rep-aliases")
    def api_ontology_upsert_rep_alias(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: OntologyRepAliasUpsertRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        from shangmao.ontology.action_registry import PreviewStaleError, execute_ontology_action

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        _require_v2_action_write(request, viewer, _ONT_OPS_WRITE_ROLES)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                stored, extra = execute_ontology_action(
                    session,
                    viewer,
                    "UPSERT_REP_ALIAS",
                    body.model_dump(mode="json", exclude={"preview_token"}),
                    as_of_date=_today_shanghai(),
                    preview_token=body.preview_token,
                )
        except PreviewStaleError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (PermissionError, ValueError, LookupError, IntegrityError) as exc:
            _raise_http(exc)
        response.headers["Cache-Control"] = "no-store"
        return {"event_id": stored.event.event_id, "seq": stored.seq, **extra}

    return router
