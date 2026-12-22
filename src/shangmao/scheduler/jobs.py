"""调度骨架。

- 晚间小结由「同步完成事件」触发（不是死等定时点）：数据没到就不报；
- 定时任务只兜底（如 21:00 仍未同步则如实提示"今日数据未同步"）；
- 所有推送经 IMGateway 抽象，本模块不直接碰企微；
- V2.0 日巡检（V2-WO-04.5）：资金安全带 + 主数据体检 -> 命中告警幂等落信号 ->
  Fail-Closed 定向推送（未配置接收人或未提供 IM 通道时一律不推送）。
"""

from __future__ import annotations

import calendar
import hashlib
import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from shangmao.actions.loop import (
    MAX_DAILY_PUSH_CAP,
    get_role_home_today_todos,
    upsert_signal_event,
)
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.finance.v2_wave1 import audit_voucher_conservation
from shangmao.im.gateway import IMGateway
from shangmao.im.v2_commands import render_today_todos_text
from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
from shangmao.reconcile.master_dirty_checks import scan_master_dirty_db
from shangmao.reconcile.safety_floor import SafetyFloorAlert, evaluate_safety_floor
from shangmao.sales.briefing import build_evening_summary, format_evening_text
from shangmao.security.egress import is_zero_egress_locked
from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db

if TYPE_CHECKING:
    from shangmao.v2_runtime import V2RuntimeContext

V2_PATROL_JOB_ID = "v2_daily_patrol"
V2_PATROL_MINUTE = 15
V2_WEEKLY_BRIEF_JOB_ID = "v2_weekly_brief"
V2_WEEKLY_FLYWHEEL_JOB_ID = "v2_weekly_flywheel"
V2_MONTHLY_REVIEW_JOB_ID = "v2_monthly_review"
IM_MORNING_WEBHOOKS_JOB_ID = "im_morning_webhooks"
IM_EVENING_WEBHOOKS_JOB_ID = "im_evening_webhooks"
TELEMETRY_PURGE_JOB_ID = "telemetry_purge"
MAX_PATROL_SIGNALS_PER_INVARIANT = 50
MAX_GROWTH_PATROL_SIGNALS = 3
MAX_GROWTH_PATROL_SCAN_STORES = 15
_ALERT_SEVERITY_RANK: dict[str, int] = {
    "critical": 0,
    "high": 1,
    "warning": 2,
    "medium": 2,
}
_ALERT_TO_SIGNAL_SEVERITY: dict[str, str] = {
    "critical": "critical",
    "high": "high",
    "medium": "medium",
    "warning": "medium",
}
_SIGNAL_ENTITY_TYPES: dict[str, str] = {
    "sf_01_ar_overdue_or_credit_breach": "customer",
    "sf_02_payment_vs_ar_gap": "ledger",
    "sf_03_large_negative_stock": "warehouse",
    "sf_04_large_return_or_reversal": "order",
    "sf_05_expired_policy_in_use": "policy",
    "sf_06_verified_cost_inversion_and_near_expiry": "product",
}
_ROLE_VISIBLE_SIGNAL_CODES: dict[str, frozenset[str]] = {
    "boss": frozenset({"sf_01", "sf_02", "sf_03", "sf_04", "sf_05", "sf_06"}),
    "finance": frozenset({"sf_01", "sf_02", "sf_03", "sf_04", "sf_05", "sf_06"}),
    "admin": frozenset({"sf_01", "sf_02", "sf_03", "sf_04", "sf_05", "sf_06"}),
    "ops": frozenset({"sf_05", "sf_06"}),
    "scm": frozenset({"sf_03"}),
    "sales": frozenset(),
}
_VOLATILE_METRIC_RE = re.compile(
    r"(?:实收|已核销|缺口|售价|成本|行亏损|单笔金额|应收累计|余额|大额负库存|数量)\s*-?[\d,]+(?:\.\d+)?"
    r"|¥\s*-?[\d,]+(?:\.\d+)?"
    r"|-?[\d,]+(?:\.\d+)?\s*(?:cents|分|元|张|家|天)",
    re.IGNORECASE,
)


def create_scheduler(
    *,
    evening_fallback: Callable[[], Any] | None = None,
    evening_hour: int = 21,
    v2_patrol: Callable[[], Any] | None = None,
    v2_patrol_hour: int = 8,
    v2_weekly_brief: Callable[[], Any] | None = None,
    v2_weekly_flywheel: Callable[[], Any] | None = None,
    v2_monthly_review: Callable[[], Any] | None = None,
    im_morning_webhooks: Callable[[], Any] | None = None,
    im_morning_hour: int = 8,
    im_morning_minute: int = 30,
    im_evening_webhooks: Callable[[], Any] | None = None,
    im_evening_hour: int = 20,
    im_evening_minute: int = 30,
    telemetry_purge: Callable[[], Any] | None = None,
    telemetry_purge_hour: int = 3,
    telemetry_purge_minute: int = 20,
) -> BackgroundScheduler:
    """创建调度器（默认不 start，由应用生命周期管理）。

    - v2_patrol：每日 08:15（可调小时）V2.0 日巡检；
    - v2_weekly_brief：每周一 08:30 V2.0 周度复盘简报；
    - v2_monthly_review：每月 1 日 09:00 V2.0 月度经营与策略卡复盘；
    - im_morning_webhooks / im_evening_webhooks：群机器人早晚报定时推送（V21-WO-11）。
    """
    scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    cron_opts: dict[str, Any] = {
        "replace_existing": True,
        "misfire_grace_time": 900,
        "coalesce": True,
        "max_instances": 1,
    }
    if evening_fallback is not None:
        scheduler.add_job(
            evening_fallback,
            "cron",
            hour=evening_hour,
            minute=17,
            id="evening_fallback",
            **cron_opts,
        )
    if v2_patrol is not None:
        scheduler.add_job(
            v2_patrol,
            "cron",
            hour=v2_patrol_hour,
            minute=V2_PATROL_MINUTE,
            id=V2_PATROL_JOB_ID,
            **cron_opts,
        )
    if v2_weekly_brief is not None:
        scheduler.add_job(
            v2_weekly_brief,
            "cron",
            day_of_week="mon",
            hour=8,
            minute=30,
            id=V2_WEEKLY_BRIEF_JOB_ID,
            **cron_opts,
        )
    if v2_weekly_flywheel is not None:
        scheduler.add_job(
            v2_weekly_flywheel,
            "cron",
            day_of_week="mon",
            hour=7,
            minute=30,
            id=V2_WEEKLY_FLYWHEEL_JOB_ID,
            **cron_opts,
        )
    if v2_monthly_review is not None:
        scheduler.add_job(
            v2_monthly_review,
            "cron",
            day=1,
            hour=9,
            minute=0,
            id=V2_MONTHLY_REVIEW_JOB_ID,
            **cron_opts,
        )
    if im_morning_webhooks is not None:
        scheduler.add_job(
            im_morning_webhooks,
            "cron",
            hour=im_morning_hour,
            minute=im_morning_minute,
            id=IM_MORNING_WEBHOOKS_JOB_ID,
            **cron_opts,
        )
    if im_evening_webhooks is not None:
        scheduler.add_job(
            im_evening_webhooks,
            "cron",
            hour=im_evening_hour,
            minute=im_evening_minute,
            id=IM_EVENING_WEBHOOKS_JOB_ID,
            **cron_opts,
        )
    if telemetry_purge is not None:
        scheduler.add_job(
            telemetry_purge,
            "cron",
            hour=telemetry_purge_hour,
            minute=telemetry_purge_minute,
            id=TELEMETRY_PURGE_JOB_ID,
            **cron_opts,
        )
    return scheduler


def on_sync_completed(
    session: Session, tenant: str, day: date, *, cutoff_at: str
) -> dict[str, Any]:
    """同步完成事件入口：触发晚间小结（返回可推送的文本与口径注脚）。"""
    summary = build_evening_summary(session, tenant, day, cutoff_at=cutoff_at)
    return {
        "kind": "evening_summary",
        "tenant_id": tenant,
        "text": format_evening_text(summary),
    }


def _clamp_push_cap(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return MAX_DAILY_PUSH_CAP
    return min(max(value, 1), MAX_DAILY_PUSH_CAP)


def _signal_code_for(invariant_id: str) -> str:
    """安全带不变量 ID（如 sf_01_ar_overdue_or_credit_breach）映射为注册信号码（sf_01）。"""
    return "_".join(invariant_id.split("_")[:2])


def _entity_id_for(alert: SafetyFloorAlert) -> str:
    if alert.billing_customer_id is not None:
        return str(alert.billing_customer_id)
    if alert.evidence_docs:
        return str(alert.evidence_docs[0])
    return "tenant"


def _alert_priority_key(alert: SafetyFloorAlert) -> tuple[int, int, int, str]:
    sev = _ALERT_SEVERITY_RANK.get(alert.severity, 9)
    has_amt = 0 if alert.amount_cents is not None else 1
    neg_amt = -(alert.amount_cents) if alert.amount_cents is not None else 0
    first_doc = alert.evidence_docs[0] if alert.evidence_docs else ""
    return (sev, has_amt, neg_amt, first_doc)


def _stable_alert_dedup_base(alert: SafetyFloorAlert, as_of_date: date) -> str:
    """构造不随金额排序漂移的稳定去重前缀。

    优先使用告警自带的数据库源实体主键 source_entity_key（如 sline:123 / inv:1:2 / ret:DOC），
    缺省时仅剥离易变金额/数量字面量（保留单号与数字条码/SKU 编码），彻底杜绝同单多品串绑。
    """
    cust_tok = str(alert.billing_customer_id) if alert.billing_customer_id is not None else "tenant"
    if alert.source_entity_key and alert.source_entity_key.strip():
        raw_sig = f"src:{alert.source_entity_key.strip()}"
    else:
        doc_tok = "|".join(sorted({str(d).strip() for d in alert.evidence_docs if str(d).strip()}))
        norm_detail = _VOLATILE_METRIC_RE.sub("#", alert.detail or "")
        raw_sig = f"{doc_tok}\x1f{norm_detail}\x1f{alert.missing_data_disclosure or ''}"
    fp = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:16]
    return f"v2_sf:{alert.invariant_id}:{cust_tok}:{fp}"


def _persist_safety_alerts(
    session: Session,
    tenant: str,
    as_of_date: date,
    alerts: Sequence[SafetyFloorAlert],
    *,
    max_per_invariant: int = MAX_PATROL_SIGNALS_PER_INVARIANT,
) -> tuple[list[int], list[str], list[str], dict[str, int]]:
    """把 critical / high / medium 安全带告警按严重度与金额优先幂等写入 sig_signal_events。

    大盘账套单类告警可能高达数千条；每类按优先级封顶写入 max_per_invariant 条并显式披露余数，
    去重键绑定单据与去数主体指纹，绝不随同日金额变动导致排序换绑串单。
    """
    cap = (
        MAX_PATROL_SIGNALS_PER_INVARIANT
        if isinstance(max_per_invariant, bool) or not isinstance(max_per_invariant, int)
        else min(max(max_per_invariant, 1), 500)
    )
    by_inv: dict[str, list[SafetyFloorAlert]] = {}
    for alert in alerts:
        if alert.severity not in _ALERT_TO_SIGNAL_SEVERITY:
            continue
        by_inv.setdefault(alert.invariant_id, []).append(alert)

    selected: list[SafetyFloorAlert] = []
    disclosures: list[str] = []
    capped_by_invariant: dict[str, int] = {}
    for inv_id in sorted(by_inv):
        ranked = sorted(by_inv[inv_id], key=_alert_priority_key)
        selected.extend(ranked[:cap])
        if len(ranked) > cap:
            rem = len(ranked) - cap
            capped_by_invariant[inv_id] = rem
            disclosures.append(
                f"日巡检已按严重度与涉及金额优先入库 {inv_id} 前 {cap} 条信号"
                f"（另有 {rem} 条已汇总于全量安全底线体检，不视为平安）"
            )

    upserted_ids: list[int] = []
    failures: list[str] = []
    seen_keys: set[str] = set()
    for alert in selected:
        sig_severity = _ALERT_TO_SIGNAL_SEVERITY[alert.severity]
        base_key = _stable_alert_dedup_base(alert, as_of_date)
        dedup_key = base_key
        ordinal = 2
        while dedup_key in seen_keys:
            dedup_key = f"{base_key}:{ordinal}"
            ordinal += 1
        seen_keys.add(dedup_key)
        detail = (
            f"{alert.detail}（{alert.missing_data_disclosure}）"
            if alert.missing_data_disclosure
            else alert.detail
        )
        try:
            with session.begin_nested():
                result = upsert_signal_event(
                    session,
                    tenant,
                    dedup_key=dedup_key,
                    signal_code=_signal_code_for(alert.invariant_id),
                    entity_type=_SIGNAL_ENTITY_TYPES.get(alert.invariant_id, "tenant"),
                    entity_id=_entity_id_for(alert),
                    severity=sig_severity,
                    title=alert.title,
                    detail=detail,
                    billing_customer_id=alert.billing_customer_id,
                    amount_cents=alert.amount_cents,
                    evidence_docs=alert.evidence_docs,
                )
        except (ValueError, PermissionError, SQLAlchemyError) as exc:
            failures.append(f"{alert.invariant_id}: {exc.__class__.__name__}")
            continue
        upserted_ids.append(result.signal_id)
        if result.disclosure:
            disclosures.append(result.disclosure)
    return upserted_ids, failures, disclosures, capped_by_invariant


def _run_growth_risk_patrol(
    session: Session,
    tenant: str,
    as_of_date: date,
    *,
    max_signals: int = MAX_GROWTH_PATROL_SIGNALS,
    max_scan_stores: int = MAX_GROWTH_PATROL_SCAN_STORES,
    config_dir: Path | None = None,
) -> tuple[list[int], list[dict[str, Any]], list[str]]:
    """阶段 4C：把四层增长思考（主动控供 / 赊销压货 / 老店假流失）接入每日 08:15 自动巡检。

    硬约束：
    - 诊断取数全部在独立只读 PG 事务（transaction_read_only=on + FORCE RLS）中运行；
    - 严守克制底线：仅在诊断证据支持对应问题时落信号，绝不把 hold_no_action/待核误报成告警；
    - 回款异常落 sf_02（管理、财务可见），主动控供与压货风险落 S4，
      换人交接断档与老店假流失落 S5（绑定 billing_customer_id，业务员仅见本人辖区）；
    - 每日每租户至多落 3 条高价值增长信号，绝不刷屏，并同步留存不可变诊断快照喂给飞轮。
    """
    from shangmao.diagnosis import (
        diagnose_credit_stuffing_from_db,
        diagnose_hidden_churn_from_db,
        diagnose_people_supply_from_db,
        record_diagnosis_snapshot_db,
    )

    role_val = str(session.scalar(text("SELECT current_setting('app.role', true)")) or "").strip()
    user_val = (
        str(session.scalar(text("SELECT current_setting('app.user_id', true)")) or "").strip()
        or "daily-patrol"
    )
    if role_val not in ("boss", "finance", "admin"):
        return [], [], []

    lookback_start = as_of_date - timedelta(days=180)
    win_end = as_of_date + timedelta(days=1)
    win_start = win_end - timedelta(days=30)
    base_end = win_start
    base_start = base_end - timedelta(days=30)

    store_rows = (
        session.execute(
            text(
                """
                SELECT v.canonical_key,
                       MAX(v.name) AS store_name,
                       (ARRAY_AGG(o.billing_customer_id ORDER BY o.business_date DESC,
                                  o.order_id DESC))[1] AS billing_customer_id,
                       COUNT(DISTINCT o.business_date) AS order_days,
                       COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents), 0) AS total_sales_cents
                FROM std_sales_orders o
                JOIN v_canonical_customers v
                  ON v.tenant_id = o.tenant_id
                 AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                JOIN std_sales_order_lines l
                  ON l.tenant_id = o.tenant_id
                 AND l.order_id = o.order_id AND NOT l.is_free_gift
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed'
                  AND NOT o.is_reversal
                  AND o.business_date >= :d0
                  AND o.business_date <= :as_of
                  AND NOT EXISTS (
                      SELECT 1 FROM std_sales_orders rv
                       WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal
                         AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id
                         AND rv.business_date <= :as_of)
                GROUP BY v.canonical_key
                HAVING COUNT(DISTINCT o.business_date) >= 3
                ORDER BY COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents), 0) DESC,
                         v.canonical_key ASC
                LIMIT :lim
                """
            ),
            {"t": tenant, "d0": lookback_start, "as_of": as_of_date, "lim": max_scan_stores},
        )
        .mappings()
        .all()
    )
    if not store_rows:
        return [], [], []

    bind = session.get_bind()
    eng: Engine = bind if isinstance(bind, Engine) else bind.engine

    # 候选优先级：主动控供(0) > 赊销/压货(1) > 业务员换人断档(2) > 老店假流失(3)
    candidates: list[tuple[int, int, dict[str, Any], Any]] = []
    try:
        with rls_session(tenant, user_val, role_val, engine=eng, read_only=True) as ro_s:
            for row in store_rows:
                store_ck = str(row["canonical_key"])
                store_nm = str(row["store_name"] or store_ck)
                bill_cid = int(row["billing_customer_id"]) if row["billing_customer_id"] else None
                sales_c = int(row["total_sales_cents"] or 0)

                # 1) 业务员高应收主动控供 / 换人断档（每店独立 savepoint，防异常污染事务）
                try:
                    with ro_s.begin_nested():
                        p_rep = diagnose_people_supply_from_db(
                            ro_s,
                            tenant,
                            case_id=f"PATROL-P-{store_ck[-14:]}",
                            store_canonical_key=store_ck,
                            as_of_date=as_of_date,
                            role=role_val,
                        )
                    p_stage = p_rep.current_judgment.fault_stage
                    if p_rep.current_judgment.status == "supported" and p_stage in (
                        "ar_pressure_suppression",
                        "assignment_continuity",
                        "rep_portfolio_contrast",
                    ):
                        is_ar = p_stage == "ar_pressure_suppression"
                        dp = p_rep.risk_growth_dual_path
                        dual_note = (
                            f"｜双路径待拍板：防守={dp.defense_path.action_summary}；"
                            f"进攻={dp.offense_path.action_summary}"
                            if (
                                is_ar
                                and dp is not None
                                and dp.triggered
                                and dp.defense_path
                                and dp.offense_path
                            )
                            else ""
                        )
                        candidates.append(
                            (
                                0 if is_ar else 2,
                                -sales_c,
                                {
                                    "skill_id": p_rep.skill_id,
                                    "store_ck": store_ck,
                                    "store_name": store_nm,
                                    "billing_customer_id": None if is_ar else bill_cid,
                                    "signal_code": "S4" if is_ar else "S5",
                                    "severity": "high",
                                    "title": (
                                        f"【日巡检·主动控供】「{store_nm}」"
                                        f"{p_rep.current_judgment.headline[:60]}"
                                        if is_ar
                                        else f"【日巡检·交接断档】「{store_nm}」"
                                        f"{p_rep.current_judgment.headline[:60]}"
                                    ),
                                    "detail": (
                                        f"初判：{p_rep.current_judgment.headline}；"
                                        f"另一解释：{p_rep.strongest_alternative.label}；"
                                        f"优先验证：{p_rep.priority_action.label}{dual_note}"
                                    ),
                                    "fault_stage": p_stage,
                                },
                                p_rep,
                            )
                        )
                        continue
                except (LookupError, ValueError, PermissionError, SQLAlchemyError) as exc:
                    logging.getLogger(__name__).warning(
                        "growth patrol people_supply skipped (%s)", type(exc).__name__
                    )

                # 2) 赊销虚假繁荣 / 期末压货透支
                try:
                    with ro_s.begin_nested():
                        c_rep = diagnose_credit_stuffing_from_db(
                            ro_s,
                            tenant,
                            case_id=f"PATROL-C-{store_ck[-14:]}",
                            store_canonical_key=store_ck,
                            baseline_start=base_start,
                            baseline_end=base_end,
                            current_start=win_start,
                            current_end=win_end,
                            role=role_val,
                        )
                    c_stage = c_rep.current_judgment.fault_stage
                    if c_rep.current_judgment.status == "supported" and c_stage in (
                        "cash_collection_match",
                        "return_quality",
                        "mix_health",
                    ):
                        dp = c_rep.risk_growth_dual_path
                        dual_note = (
                            f"｜双路径待拍板：防守={dp.defense_path.action_summary}；"
                            f"进攻={dp.offense_path.action_summary}"
                            if (
                                dp is not None
                                and dp.triggered
                                and dp.defense_path
                                and dp.offense_path
                            )
                            else ""
                        )
                        candidates.append(
                            (
                                1,
                                -sales_c,
                                {
                                    "skill_id": c_rep.skill_id,
                                    "store_ck": store_ck,
                                    "store_name": store_nm,
                                    "billing_customer_id": (
                                        bill_cid if c_stage == "cash_collection_match" else None
                                    ),
                                    "signal_code": (
                                        "sf_02" if c_stage == "cash_collection_match" else "S4"
                                    ),
                                    "evidence_docs": [
                                        e.record_id
                                        for e in c_rep.case_evidence
                                        if e.evidence_id == "EV-CS-CUR" and e.record_id
                                    ]
                                    if c_stage == "cash_collection_match"
                                    else [],
                                    "severity": "high",
                                    "title": (
                                        f"【日巡检·赊销压货】「{store_nm}」"
                                        f"{c_rep.current_judgment.headline[:60]}"
                                    ),
                                    "detail": (
                                        f"初判：{c_rep.current_judgment.headline}；"
                                        f"另一解释：{c_rep.strongest_alternative.label}；"
                                        f"优先验证：{c_rep.priority_action.label}{dual_note}"
                                    ),
                                    "fault_stage": c_stage,
                                },
                                c_rep,
                            )
                        )
                        continue
                except (LookupError, ValueError, PermissionError, SQLAlchemyError) as exc:
                    logging.getLogger(__name__).warning(
                        "growth patrol credit_stuffing skipped (%s)", type(exc).__name__
                    )

                # 3) 老店假流失（自动采用老板签认生效的校准超期倍数）
                try:
                    with ro_s.begin_nested():
                        h_rep = diagnose_hidden_churn_from_db(
                            ro_s,
                            tenant,
                            case_id=f"PATROL-H-{store_ck[-14:]}",
                            store_canonical_key=store_ck,
                            as_of_date=as_of_date,
                            role=role_val,
                            config_dir=config_dir,
                        )
                    if h_rep.current_judgment.status == "supported":
                        h_stage = h_rep.current_judgment.fault_stage
                        is_ar_lock = h_stage == "ar_lock_check"
                        v3_meta = h_rep.local_model_diagnosis
                        v3_note = (
                            f"｜本地V3.1：{v3_meta.get('verdict_label_zh') or v3_meta.get('label')}"
                            if isinstance(v3_meta, dict) and v3_meta.get("source") == "local_model"
                            else ""
                        )
                        candidates.append(
                            (
                                3,
                                -sales_c,
                                {
                                    "skill_id": h_rep.skill_id,
                                    "store_ck": store_ck,
                                    "store_name": store_nm,
                                    "billing_customer_id": None if is_ar_lock else bill_cid,
                                    "signal_code": "S4" if is_ar_lock else "S5",
                                    "severity": "medium",
                                    "title": (
                                        f"【日巡检·老店停购】「{store_nm}」"
                                        f"{h_rep.current_judgment.headline[:60]}"
                                    ),
                                    "detail": (
                                        f"初判：{h_rep.current_judgment.headline}；"
                                        f"另一解释：{h_rep.strongest_alternative.label}；"
                                        f"优先验证：{h_rep.priority_action.label}{v3_note}"
                                    ),
                                    "fault_stage": h_stage,
                                    "model_binding": h_rep.model_binding,
                                },
                                h_rep,
                            )
                        )
                except (LookupError, ValueError, PermissionError, SQLAlchemyError) as exc:
                    logging.getLogger(__name__).warning(
                        "growth patrol hidden_churn skipped (%s)", type(exc).__name__
                    )
    except (LookupError, ValueError, PermissionError, SQLAlchemyError):
        return [], [], []

    if not candidates:
        return [], [], []

    candidates.sort(key=lambda x: (x[0], x[1], x[2]["store_ck"]))
    chosen = candidates[: max(1, min(int(max_signals), 10))]
    upserted_ids: list[int] = []
    findings_out: list[dict[str, Any]] = []
    disclosures: list[str] = []

    for _prio, _neg_sales, meta, rep_obj in chosen:
        dedup_key = f"v2_growth:{meta['skill_id']}:{meta['store_ck']}"
        if meta["signal_code"] == "sf_02":
            dedup_key += ":cash_collection_match"
        try:
            with session.begin_nested():
                res = upsert_signal_event(
                    session,
                    tenant,
                    dedup_key=dedup_key,
                    signal_code=meta["signal_code"],
                    entity_type="customer",
                    entity_id=meta["store_ck"],
                    severity=meta["severity"],
                    title=meta["title"],
                    detail=meta["detail"],
                    billing_customer_id=meta["billing_customer_id"],
                    amount_cents=None,
                    evidence_docs=meta.get("evidence_docs", []),
                    reopen_if_closed=True,
                )
                snap = record_diagnosis_snapshot_db(
                    session,
                    tenant,
                    rep_obj,
                    observation_date=as_of_date,
                    created_by=user_val,
                    created_by_role=role_val,
                )
            upserted_ids.append(res.signal_id)
            findings_out.append(
                {
                    "signal_id": res.signal_id,
                    "signal_code": meta["signal_code"],
                    "skill_id": meta["skill_id"],
                    "store_canonical_key": meta["store_ck"],
                    "store_name": meta["store_name"],
                    "fault_stage": meta["fault_stage"],
                    "model_binding": rep_obj.model_binding,
                    "detail": meta["detail"],
                    "snapshot_id": snap["snapshot_id"],
                }
            )
        except (ValueError, PermissionError, SQLAlchemyError):
            continue

    if len(candidates) > len(chosen):
        disclosures.append(
            f"四层增长日巡检共识别 {len(candidates)} 家门店异常，"
            f"按风险优先已克制入库前 {len(chosen)} 条（防刷屏）。"
        )
    return upserted_ids, findings_out, disclosures


def run_v2_daily_patrol(
    session: Session,
    tenant: str,
    as_of_date: date,
    *,
    im: IMGateway | None = None,
    recipients_by_role: Mapping[str, Sequence[str]] | None = None,
    daily_push_cap: int = MAX_DAILY_PUSH_CAP,
    engine: Engine | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """V2.0 单事务体检落信号入口（禁止提交前另开连接推送，推送请走 run_v2_daily_patrol_cycle）。"""
    if recipients_by_role or im is not None:
        raise ValueError(
            "单事务入口 run_v2_daily_patrol 禁止在提交前另开连接推送，"
            "请改用两阶段事务入口 run_v2_daily_patrol_cycle"
        )
    _ = (daily_push_cap, engine)
    safety_report = evaluate_safety_floor(session, tenant, as_of_date=as_of_date)
    dirty_report = scan_master_dirty_db(session, tenant, as_of_date=as_of_date)
    upserted_ids, upsert_failures, upsert_disclosures, capped_by_inv = _persist_safety_alerts(
        session, tenant, as_of_date, safety_report.alerts
    )
    growth_sig_ids, growth_findings, growth_disclosures = _run_growth_risk_patrol(
        session, tenant, as_of_date, config_dir=config_dir
    )
    all_upserted_ids = [*upserted_ids, *growth_sig_ids]
    session.flush()

    return {
        "kind": "v2_daily_patrol",
        "tenant_id": tenant,
        "as_of_date": as_of_date.isoformat(),
        "safety_alert_count": len(safety_report.alerts),
        "safety_critical_count": sum(1 for a in safety_report.alerts if a.severity == "critical"),
        "growth_patrol_alert_count": len(growth_findings),
        "growth_patrol_findings": growth_findings,
        "capped_alert_count": sum(capped_by_inv.values()),
        "capped_by_invariant": capped_by_inv,
        "dirty_blocking_count": dirty_report.blocking_count,
        "dirty_finding_count": len(dirty_report.findings),
        "upserted_signal_ids": all_upserted_ids,
        "signal_upsert_failures": upsert_failures,
        "pushed_count": 0,
        "push_recipients": [],
        "push_failures": [],
        "disclosures": [
            *safety_report.disclosures,
            *dirty_report.disclosures,
            *upsert_disclosures,
            *growth_disclosures,
        ],
    }


def run_v2_daily_patrol_cycle(
    tenant: str,
    as_of_date: date,
    *,
    patrol_user_id: str,
    patrol_role: str = "finance",
    im: IMGateway | None = None,
    recipients_by_role: Mapping[str, Sequence[str]] | None = None,
    daily_push_cap: int = MAX_DAILY_PUSH_CAP,
    engine: Engine | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """两阶段事务日巡检：Tx1 提交信号落库，Tx2 按各自 RLS 会话推送，确保新信号立即可见。"""
    if patrol_role not in ("boss", "finance", "admin"):
        raise PermissionError(
            f"全量安全带日巡检需要 boss/finance/admin 岗位以写入 sf_01..sf_06：{patrol_role!r}"
        )
    eng = engine if engine is not None else app_engine()
    # Tx1：体检并提交信号
    with rls_session(tenant, patrol_user_id, patrol_role, engine=eng) as patrol_session:
        tx1 = run_v2_daily_patrol(
            patrol_session,
            tenant,
            as_of_date,
            im=None,
            recipients_by_role=None,
            daily_push_cap=daily_push_cap,
            engine=eng,
            config_dir=config_dir,
        )
    # Tx2：此时新信号已提交，按每个接收人独立 RLS 视角读取并推送
    cap = _clamp_push_cap(daily_push_cap)
    pushed_count = 0
    push_recipients: list[dict[str, Any]] = []
    push_failures: list[dict[str, str]] = []
    if recipients_by_role and im is not None:
        seen: set[tuple[str, str]] = set()
        for role, user_ids in recipients_by_role.items():
            for uid in user_ids:
                if (role, uid) in seen:
                    continue
                seen.add((role, uid))
                try:
                    with rls_session(tenant, uid, role, engine=eng) as viewer_session:
                        report = get_role_home_today_todos(
                            viewer_session,
                            tenant,
                            role=role,
                            user_id=uid,
                            as_of_date=as_of_date,
                            daily_push_cap=cap,
                        )
                except (ValueError, PermissionError, LookupError, SQLAlchemyError) as exc:
                    push_failures.append(
                        {"role": role, "user_id": uid, "error": exc.__class__.__name__}
                    )
                    continue
                capped_map = tx1.get("capped_by_invariant") or {}
                visible_codes = _ROLE_VISIBLE_SIGNAL_CODES.get(role, frozenset())
                visible_capped = sum(
                    cnt
                    for inv_id, cnt in capped_map.items()
                    if _signal_code_for(inv_id) in visible_codes
                )
                if not report.items and visible_capped == 0:
                    continue
                try:
                    if report.items:
                        msg_text = render_today_todos_text(report)
                        if visible_capped > 0:
                            msg_text += (
                                f"\n注：本次巡检另有 {visible_capped} 条超封顶安全带告警"
                                "未进入待办，请至 /v2 资金安全带体检全量核查。"
                            )
                    else:
                        msg_text = (
                            f"【今日安全带巡检提醒｜{as_of_date.isoformat()}】\n"
                            f"本次巡检有 {visible_capped} 条超封顶安全带告警未进入待办，"
                            "请至 /v2 资金安全带体检全量核查。"
                        )
                    im.send_text(tenant, uid, msg_text)
                except Exception as exc:
                    push_failures.append(
                        {"role": role, "user_id": uid, "error": exc.__class__.__name__}
                    )
                    continue
                pushed_count += 1
                push_recipients.append(
                    {"role": role, "user_id": uid, "item_count": len(report.items)}
                )
    tx1["pushed_count"] = pushed_count
    tx1["push_recipients"] = push_recipients
    tx1["push_failures"] = push_failures
    return tx1


def build_v2_weekly_brief(
    session: Session,
    tenant: str,
    as_of_date: date,
    *,
    v2_runtime: V2RuntimeContext | None = None,
) -> dict[str, Any]:
    """V2.0 周报节奏汇总（周一早会/周五复盘，全确定性指标 + 严格 RLS + 闭区间日期护栏）。"""
    role_val = str(session.scalar(text("SELECT current_setting('app.role', true)")) or "").strip()
    if role_val not in ("boss", "finance", "ops", "scm", "admin"):
        raise PermissionError(f"当前岗位（{role_val or '未设置'}）无权生成周度经营简报")

    action_row = session.execute(
        text(
            "SELECT "
            "  COUNT(*) FILTER (WHERE status IN ('open', 'in_progress')) AS active_cnt, "
            "  COUNT(*) FILTER (WHERE status IN ('open', 'in_progress') "
            "                   AND due_date < :as_of) AS overdue_cnt, "
            "  COUNT(*) FILTER (WHERE status = 'verified_closed' "
            "                   AND (closed_at AT TIME ZONE 'Asia/Shanghai')::date >= :wk_start "
            "                   AND (closed_at AT TIME ZONE 'Asia/Shanghai')::date <= :as_of) "
            "                   AS closed_7d_cnt, "
            "  COUNT(*) FILTER (WHERE status = 'verified_closed' "
            "                   AND verification_level = 'A_direct_erp_doc' "
            "                   AND (closed_at AT TIME ZONE 'Asia/Shanghai')::date >= :wk_start "
            "                   AND (closed_at AT TIME ZONE 'Asia/Shanghai')::date <= :as_of) "
            "                   AS closed_7d_grade_a, "
            "  COUNT(*) FILTER (WHERE status = 'rejected' "
            "                   AND (closed_at AT TIME ZONE 'Asia/Shanghai')::date >= :wk_start "
            "                   AND (closed_at AT TIME ZONE 'Asia/Shanghai')::date <= :as_of) "
            "                   AS rejected_7d_cnt "
            "FROM act_action_records WHERE tenant_id = :t"
        ),
        {
            "t": tenant,
            "as_of": as_of_date,
            "wk_start": date.fromordinal(as_of_date.toordinal() - 6),
        },
    ).one()

    expiry_report = evaluate_expiry_clearance(
        session,
        tenant,
        as_of_date=as_of_date,
        rule=(v2_runtime.expiry_tier_rule if v2_runtime is not None else None),
        discount_assumptions=(
            v2_runtime.clearance_discount_assumptions if v2_runtime is not None else None
        ),
    )
    dirty_report = scan_master_dirty_db(session, tenant, as_of_date=as_of_date)

    return {
        "kind": "v2_weekly_brief",
        "tenant_id": tenant,
        "as_of_date": as_of_date.isoformat(),
        "viewer_role": role_val,
        "actions_summary": {
            "active_count": int(action_row[0] or 0),
            "overdue_count": int(action_row[1] or 0),
            "verified_closed_7d": int(action_row[2] or 0),
            "verified_closed_7d_grade_a": int(action_row[3] or 0),
            "rejected_7d": int(action_row[4] or 0),
        },
        "near_expiry_summary": {
            "sellable_batch_count": len(expiry_report.sellable_near_expiry),
            "damaged_isolated_count": len(expiry_report.damaged_isolated_batches),
            "tier_counts": dict(expiry_report.tier_counts),
            "total_known_book_cost_cents": expiry_report.total_known_book_cost_cents,
        },
        "master_dirty_summary": {
            "blocking_count": dirty_report.blocking_count,
            "total_findings": len(dirty_report.findings),
            "data_complete": dirty_report.data_complete,
        },
        "disclosures": [
            *expiry_report.disclosures[:5],
            *dirty_report.disclosures[:5],
        ],
    }


def build_v2_monthly_close_review(
    session: Session,
    tenant: str,
    *,
    baseline_period: str,
    current_period: str,
    split_dimension: str | None = None,
    v2_runtime: V2RuntimeContext | None = None,
) -> dict[str, Any]:
    """V2.0 月度经营与策略卡复盘（§3.2 老板月度复盘 + L1 瀑布 + 当期凭证守恒，仅限管理财务岗）。"""
    role_val = str(session.scalar(text("SELECT current_setting('app.role', true)")) or "").strip()
    if role_val not in ("boss", "finance", "admin"):
        raise PermissionError(f"仅老板/财务/管理员可生成月度经营与策略卡复盘，拒绝 {role_val!r}")
    if not re.fullmatch(r"^\d{4}-(?:0[1-9]|1[0-2])$", baseline_period):
        raise ValueError(f"baseline_period 必须为严格 YYYY-MM 格式，收到 {baseline_period!r}")
    if not re.fullmatch(r"^\d{4}-(?:0[1-9]|1[0-2])$", current_period):
        raise ValueError(f"current_period 必须为严格 YYYY-MM 格式，收到 {current_period!r}")

    eff_dim = split_dimension or (
        v2_runtime.waterfall_split_dimension if v2_runtime is not None else "brand_x_channel"
    )
    wf_kwargs: dict[str, Any] = {
        "baseline_period": baseline_period,
        "current_period": current_period,
        "split_dimension": eff_dim,
    }
    if v2_runtime is not None:
        wf_kwargs["max_missing_cost_sales_ratio"] = v2_runtime.missing_cost_sales_ratio_max

    waterfall = compute_gross_margin_waterfall_db(session, tenant, **wf_kwargs)
    vouchers = audit_voucher_conservation(session, tenant, period=current_period)

    year, month = int(current_period[:4]), int(current_period[5:7])
    p_start = date(year, month, 1)
    p_end_next = date(year, month, calendar.monthrange(year, month)[1]) + timedelta(days=1)

    card_rows = session.execute(
        text(
            "SELECT card_id, "
            "       COUNT(*) AS total_actions, "
            "       COUNT(*) FILTER (WHERE status = 'verified_closed') AS verified_closed, "
            "       COUNT(*) FILTER (WHERE status = 'rejected') AS ignored_count, "
            "       COUNT(*) FILTER (WHERE status = 'expired') AS expired_count "
            "FROM act_action_records "
            "WHERE tenant_id = :t "
            "  AND ((due_date >= :s AND due_date < :e_next) "
            "       OR (closed_at IS NOT NULL "
            "           AND (closed_at AT TIME ZONE 'Asia/Shanghai')::date >= :s "
            "           AND (closed_at AT TIME ZONE 'Asia/Shanghai')::date < :e_next)) "
            "GROUP BY card_id ORDER BY COUNT(*) DESC, card_id ASC"
        ),
        {"t": tenant, "s": p_start, "e_next": p_end_next},
    ).all()
    strategy_card_review: list[dict[str, Any]] = []
    for cid, tot, vc, ign, exp in card_rows:
        tot_i = int(tot)
        ign_i = int(ign)
        vc_i = int(vc)
        auto_downgrade = tot_i >= 3 and ign_i * 2 >= tot_i
        strategy_card_review.append(
            {
                "card_id": str(cid),
                "total_actions": tot_i,
                "verified_closed": vc_i,
                "ignored_count": ign_i,
                "expired_count": int(exp),
                "suggest_downgrade_or_retune": auto_downgrade,
            }
        )

    return {
        "kind": "v2_monthly_close_review",
        "tenant_id": tenant,
        "baseline_period": baseline_period,
        "current_period": current_period,
        "gross_margin_waterfall": waterfall.to_internal_payload(),
        "voucher_conservation_summary": {
            "audited_voucher_count": vouchers.audited_voucher_count,
            "balanced_count": len(vouchers.balanced_vouchers),
            "imbalanced_count": len(vouchers.imbalanced_vouchers),
            "indeterminate_count": len(vouchers.indeterminate_vouchers),
        },
        "strategy_card_review": strategy_card_review,
        "disclosures": [
            *waterfall.disclosures,
            *vouchers.disclosures,
        ],
    }


def run_im_webhook_briefs_cycle(
    tenant: str,
    *,
    report_kind: str,
    report_date: date,
    actor_user_id: str = "scheduler",
    triggered_by: str = "scheduler",
    default_cockpit_base_url: str = "",
    engine: Engine | None = None,
    http_client: Any | None = None,
    max_retries: int = 3,
    backoff_seconds: float = 0.5,
    now_sh: datetime | None = None,
    respect_subscription_schedule: bool = False,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """定时执行租户全部已启用的企微/飞书/钉钉群机器人早晚报推送（V21-WO-11，含同日幂等防重推与订阅自定义时间匹配）。"""
    from shangmao.im.webhooks import (
        ReportKind,
        build_group_brief,
        deliver_webhook_brief,
        list_webhook_subscriptions,
    )

    if report_kind not in {"morning", "evening", "test"}:
        raise ValueError(f"report_kind 仅支持 morning / evening / test，收到 {report_kind!r}")
    rk: ReportKind = report_kind  # type: ignore[assignment]

    locked, lock_reason = is_zero_egress_locked(tenant, config_dir)
    if locked:
        return {
            "kind": "im_webhook_briefs_cycle",
            "tenant_id": tenant,
            "report_kind": rk,
            "report_date": report_date.isoformat(),
            "total_matched": 0,
            "sent_count": 0,
            "failed_count": 0,
            "blocked_count": 0,
            "skipped_idempotent_count": 0,
            "skipped_not_due_count": 0,
            "zero_egress_blocked": True,
            "blocked_reason": lock_reason,
            "outcomes": [],
        }

    eng = engine if engine is not None else app_engine()
    fallback_base_url = (default_cockpit_base_url or os.getenv("SMB_PUBLIC_BASE_URL") or "").strip()

    def _sub_due_now(sub: Any) -> bool:
        if not respect_subscription_schedule or rk not in {"morning", "evening"}:
            return True
        eff_now = now_sh if now_sh is not None else datetime.now(ZoneInfo("Asia/Shanghai"))
        sub_time_raw = sub.morning_time if rk == "morning" else sub.evening_time
        raw = (sub_time_raw or "").strip()
        parts = raw.split(":")
        if len(parts) != 2:
            return True
        try:
            th, tm = int(parts[0]), int(parts[1])
        except ValueError:
            return True
        if not (0 <= th <= 23 and 0 <= tm <= 59):
            return True
        target_min = th * 60 + tm
        now_min = eff_now.hour * 60 + eff_now.minute
        if now_min < target_min:
            return False
        created_at = getattr(sub, "created_at", None)
        if isinstance(created_at, datetime):
            c_sh = (
                created_at.astimezone(ZoneInfo("Asia/Shanghai"))
                if created_at.tzinfo is not None
                else created_at.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            )
            if c_sh.date() == eff_now.date() and (c_sh.hour * 60 + c_sh.minute) > target_min:
                return False
        return True

    # 1. 只读事务读取启用中的匹配订阅、检查自定义时点与同日幂等并构建对应分组早晚报
    jobs_to_send: list[tuple[Any, Any]] = []
    skipped_idempotent = 0
    skipped_not_due = 0
    with rls_session(tenant, actor_user_id, "admin", engine=eng, read_only=True) as ro_s:
        subs = list_webhook_subscriptions(ro_s, tenant_id=tenant, only_enabled=True)
        for sub in subs:
            if rk != "test" and sub.schedule_kind not in {rk, "both"}:
                continue
            if not _sub_due_now(sub):
                skipped_not_due += 1
                continue
            if triggered_by == "scheduler" and rk in {"morning", "evening"}:
                already_sent = ro_s.scalar(
                    text(
                        "SELECT 1 FROM im_webhook_delivery_logs"
                        " WHERE tenant_id = :t"
                        "   AND subscription_id = :sid"
                        "   AND report_kind = :rk"
                        "   AND report_date = :rd"
                        "   AND status IN ('sent', 'blocked_sensitive', 'blocked_ssrf', 'failed')"
                        "   AND triggered_by = 'scheduler'"
                        " LIMIT 1"
                    ),
                    {
                        "t": tenant,
                        "sid": sub.subscription_id,
                        "rk": rk,
                        "rd": report_date,
                    },
                )
                if already_sent:
                    skipped_idempotent += 1
                    continue
            brief = build_group_brief(
                ro_s,
                tenant_id=tenant,
                actor_user_id=actor_user_id,
                report_kind=rk,
                report_date=report_date,
                audience_level=sub.audience_level,
                cockpit_base_url=sub.cockpit_base_url or fallback_base_url,
            )
            jobs_to_send.append((sub, brief))

    # 2. 逐条外发（加租户×订阅 PG 事务咨询锁防并发双发 + 带 SSRF/敏感字段拦截与重试）
    outcomes: list[dict[str, Any]] = []
    for sub, brief in jobs_to_send:
        with rls_session(tenant, actor_user_id, "admin", engine=eng) as wr_s:
            if triggered_by == "scheduler" and rk in {"morning", "evening"}:
                wr_s.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:lk))"),
                    {"lk": f"imwh:{tenant}:{sub.subscription_id}:{rk}:{report_date.isoformat()}"},
                )
                dup_done = wr_s.scalar(
                    text(
                        "SELECT 1 FROM im_webhook_delivery_logs"
                        " WHERE tenant_id = :t"
                        "   AND subscription_id = :sid"
                        "   AND report_kind = :rk"
                        "   AND report_date = :rd"
                        "   AND status IN ('sent', 'blocked_sensitive', 'blocked_ssrf', 'failed')"
                        "   AND triggered_by = 'scheduler'"
                        " LIMIT 1"
                    ),
                    {
                        "t": tenant,
                        "sid": sub.subscription_id,
                        "rk": rk,
                        "rd": report_date,
                    },
                )
                if dup_done:
                    skipped_idempotent += 1
                    continue
            out = deliver_webhook_brief(
                wr_s,
                sub,
                brief,
                triggered_by=triggered_by,
                http_client=http_client,
                max_retries=max_retries,
                backoff_seconds=backoff_seconds,
                config_dir=config_dir,
            )
            outcomes.append(out.to_dict())

    return {
        "kind": "im_webhook_briefs_cycle",
        "tenant_id": tenant,
        "report_kind": rk,
        "report_date": report_date.isoformat(),
        "total_matched": len(jobs_to_send) + skipped_idempotent + skipped_not_due,
        "sent_count": sum(1 for o in outcomes if o["status"] == "sent"),
        "failed_count": sum(1 for o in outcomes if o["status"] == "failed"),
        "blocked_count": sum(
            1
            for o in outcomes
            if o["status"] in {"blocked_sensitive", "blocked_ssrf", "blocked_zero_egress"}
        ),
        "skipped_idempotent_count": skipped_idempotent,
        "skipped_not_due_count": skipped_not_due,
        "zero_egress_blocked": False,
        "outcomes": outcomes,
    }


def run_weekly_flywheel_cycle(
    tenant: str,
    *,
    as_of_date: date,
    actor_user_id: str = "flywheel-scheduler",
    engine: Engine | None = None,
    triggered_by: str = "scheduler",
) -> dict[str, Any]:
    """阶段 4：每周定时持续回测自学习飞轮任务（单租户 RLS 隔离，绝不自动改生产参数）。

    执行链路：
    1. 在租户隔离 rls_session 内自动核对 T+7/14/30 ERP 客观实绩回填；
    2. 跑严格时间切分历史阈值赛马 + 因果前向反馈回测 + 中英文盲区新工具孵化；
    3. 所有新提案强制落为 status='pending_human_promotion' 且 auto_applied=False，等待老板签认。
    """
    from shangmao.diagnosis.flywheel_store import run_flywheel_learning_cycle_db

    eng = engine if engine is not None else app_engine()
    with rls_session(tenant, actor_user_id, "admin", engine=eng) as session:
        res = run_flywheel_learning_cycle_db(
            session,
            tenant,
            as_of_date=as_of_date,
            role="admin",
            triggered_by=triggered_by,
        )
    return {"kind": "v2_weekly_flywheel_cycle", **res}


def run_telemetry_purge_cycle(
    *,
    engine: Engine | None = None,
    actor_user_id: str = "scheduler",
) -> dict[str, Any]:
    """AR-F9：按租户发现并清理过期遥测事件（强制 RLS 隔离，逐租户独立事务）。"""
    from shangmao.db.session import system_session
    from shangmao.telemetry import purge_expired

    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as sys_s:
        tenants = [
            str(tid)
            for tid in sys_s.execute(
                text("SELECT tenant_id FROM fn_scheduler_list_telemetry_tenants()")
            ).scalars()
            if tid
        ]
    deleted_total = 0
    error_count = 0
    for tid in tenants:
        try:
            with rls_session(tid, actor_user_id, "admin", engine=eng) as rls_s:
                deleted_total += int(purge_expired(rls_s))
        except Exception:
            logging.getLogger(__name__).warning(
                "telemetry_purge_cycle failed for tenant=%s", tid, exc_info=True
            )
            error_count += 1
    return {
        "kind": "telemetry_purge_cycle",
        "tenants_count": len(tenants),
        "deleted_count": deleted_total,
        "error_count": error_count,
    }
