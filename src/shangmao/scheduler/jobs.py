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
import os
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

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
from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db

if TYPE_CHECKING:
    from shangmao.v2_runtime import V2RuntimeContext

V2_PATROL_JOB_ID = "v2_daily_patrol"
V2_PATROL_MINUTE = 15
V2_WEEKLY_BRIEF_JOB_ID = "v2_weekly_brief"
V2_MONTHLY_REVIEW_JOB_ID = "v2_monthly_review"
IM_MORNING_WEBHOOKS_JOB_ID = "im_morning_webhooks"
IM_EVENING_WEBHOOKS_JOB_ID = "im_evening_webhooks"
MAX_PATROL_SIGNALS_PER_INVARIANT = 50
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
    r"(?:实收|已核销|缺口|售价|成本|行亏损|单笔金额|应收累计|余额|大额负库存|数量)\s*-?\d+(?:\.\d+)?"
    r"|-?\d+(?:\.\d+)?\s*(?:cents|分|元|张|家|天)",
    re.IGNORECASE,
)


def create_scheduler(
    *,
    evening_fallback: Callable[[], Any] | None = None,
    evening_hour: int = 21,
    v2_patrol: Callable[[], Any] | None = None,
    v2_patrol_hour: int = 8,
    v2_weekly_brief: Callable[[], Any] | None = None,
    v2_monthly_review: Callable[[], Any] | None = None,
    im_morning_webhooks: Callable[[], Any] | None = None,
    im_morning_hour: int = 8,
    im_morning_minute: int = 30,
    im_evening_webhooks: Callable[[], Any] | None = None,
    im_evening_hour: int = 20,
    im_evening_minute: int = 30,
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
            evening_fallback, "cron", hour=evening_hour, minute=17,
            id="evening_fallback", **cron_opts,
        )
    if v2_patrol is not None:
        scheduler.add_job(
            v2_patrol, "cron", hour=v2_patrol_hour, minute=V2_PATROL_MINUTE,
            id=V2_PATROL_JOB_ID, **cron_opts,
        )
    if v2_weekly_brief is not None:
        scheduler.add_job(
            v2_weekly_brief, "cron", day_of_week="mon", hour=8, minute=30,
            id=V2_WEEKLY_BRIEF_JOB_ID, **cron_opts,
        )
    if v2_monthly_review is not None:
        scheduler.add_job(
            v2_monthly_review, "cron", day=1, hour=9, minute=0,
            id=V2_MONTHLY_REVIEW_JOB_ID, **cron_opts,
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
    return f"v2_sf:{alert.invariant_id}:{cust_tok}:{fp}:{as_of_date.isoformat()}"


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


def run_v2_daily_patrol(
    session: Session,
    tenant: str,
    as_of_date: date,
    *,
    im: IMGateway | None = None,
    recipients_by_role: Mapping[str, Sequence[str]] | None = None,
    daily_push_cap: int = MAX_DAILY_PUSH_CAP,
    engine: Engine | None = None,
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
    session.flush()

    return {
        "kind": "v2_daily_patrol",
        "tenant_id": tenant,
        "as_of_date": as_of_date.isoformat(),
        "safety_alert_count": len(safety_report.alerts),
        "safety_critical_count": sum(
            1 for a in safety_report.alerts if a.severity == "critical"
        ),
        "capped_alert_count": sum(capped_by_inv.values()),
        "capped_by_invariant": capped_by_inv,
        "dirty_blocking_count": dirty_report.blocking_count,
        "dirty_finding_count": len(dirty_report.findings),
        "upserted_signal_ids": upserted_ids,
        "signal_upsert_failures": upsert_failures,
        "pushed_count": 0,
        "push_recipients": [],
        "push_failures": [],
        "disclosures": [
            *safety_report.disclosures,
            *dirty_report.disclosures,
            *upsert_disclosures,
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
) -> dict[str, Any]:
    """定时执行租户全部已启用的企微/飞书/钉钉群机器人早晚报推送（V21-WO-11，含同日幂等防重推）。"""
    from shangmao.im.webhooks import (
        ReportKind,
        build_group_brief,
        deliver_webhook_brief,
        list_webhook_subscriptions,
    )

    if report_kind not in {"morning", "evening", "test"}:
        raise ValueError(f"report_kind 仅支持 morning / evening / test，收到 {report_kind!r}")
    rk: ReportKind = report_kind  # type: ignore[assignment]
    eng = engine if engine is not None else app_engine()
    fallback_base_url = (
        default_cockpit_base_url or os.getenv("SMB_PUBLIC_BASE_URL") or ""
    ).strip()

    # 1. 只读事务读取启用中的匹配订阅、检查同日幂等并构建对应分组早晚报
    jobs_to_send: list[tuple[Any, Any]] = []
    skipped_idempotent = 0
    with rls_session(tenant, actor_user_id, "admin", engine=eng, read_only=True) as ro_s:
        subs = list_webhook_subscriptions(ro_s, tenant_id=tenant, only_enabled=True)
        for sub in subs:
            if rk != "test" and sub.schedule_kind not in {rk, "both"}:
                continue
            if triggered_by == "scheduler" and rk in {"morning", "evening"}:
                already_sent = ro_s.scalar(
                    text(
                        "SELECT 1 FROM im_webhook_delivery_logs"
                        " WHERE tenant_id = :t"
                        "   AND subscription_id = :sid"
                        "   AND report_kind = :rk"
                        "   AND report_date = :rd"
                        "   AND status = 'sent'"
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

    # 2. 逐条外发（带 SSRF / 业务群敏感字段拦截 + 重试）并记录审计日志
    outcomes: list[dict[str, Any]] = []
    for sub, brief in jobs_to_send:
        with rls_session(tenant, actor_user_id, "admin", engine=eng) as wr_s:
            out = deliver_webhook_brief(
                wr_s,
                sub,
                brief,
                triggered_by=triggered_by,
                http_client=http_client,
                max_retries=max_retries,
                backoff_seconds=backoff_seconds,
            )
            outcomes.append(out.to_dict())

    return {
        "kind": "im_webhook_briefs_cycle",
        "tenant_id": tenant,
        "report_kind": rk,
        "report_date": report_date.isoformat(),
        "total_matched": len(jobs_to_send) + skipped_idempotent,
        "sent_count": sum(1 for o in outcomes if o["status"] == "sent"),
        "failed_count": sum(1 for o in outcomes if o["status"] == "failed"),
        "blocked_count": sum(
            1 for o in outcomes if o["status"] in {"blocked_sensitive", "blocked_ssrf"}
        ),
        "skipped_idempotent_count": skipped_idempotent,
        "outcomes": outcomes,
    }
