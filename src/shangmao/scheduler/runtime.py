"""后台定时调度器运行时生命周期管理（PG 咨询锁互斥 + 触发期租户发现 + 异常隔离，Plan A / P0-4）。

安全红线：
1. 默认关闭（create_app(enable_scheduler=False)），仅 `smb serve` 在非演示、非测试模式下显式启用；
2. 跨进程防重推：通过专用常驻连接持有 PostgreSQL 会话级咨询锁（pg_try_advisory_lock），
   多 worker / --reload 下仅有 1 个进程真正启动调度器；
3. 严禁使用超级用户连接；租户发现经 `system_session` + `fn_scheduler_list_active_webhook_tenants`，
   随后每个租户在各自的 `rls_session` 内执行早晚报推送；
4. 启动阶段不因数据库暂时不可达而阻断 Web 服务启动；日志严禁输出 Webhook URL 或租户凭据。
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session, system_session
from shangmao.scheduler.jobs import (
    IM_EVENING_WEBHOOKS_JOB_ID,
    IM_MORNING_WEBHOOKS_JOB_ID,
    TELEMETRY_PURGE_JOB_ID,
    V2_MONTHLY_REVIEW_JOB_ID,
    V2_PATROL_JOB_ID,
    V2_WEEKLY_BRIEF_JOB_ID,
    V2_WEEKLY_FLYWHEEL_JOB_ID,
    build_v2_monthly_close_review,
    build_v2_weekly_brief,
    create_scheduler,
    on_sync_completed,
    run_im_webhook_briefs_cycle,
    run_telemetry_purge_cycle,
    run_v2_daily_patrol_cycle,
    run_weekly_flywheel_cycle,
)
from shangmao.v2_runtime import resolve_tenant_v2_runtime

logger = logging.getLogger("shangmao.scheduler.runtime")

# 固定 64 位咨询锁 ID（仅用于啄客AI 群机器人定时调度单实例互斥）
SCHEDULER_ADVISORY_LOCK_KEY = 7384910265412891
_HHMM_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")


def parse_hhmm(raw: str | None, *, default: tuple[int, int]) -> tuple[int, int]:
    """严格解析 HH:MM 时间字符串；非法值记录警告并安全回退默认值。"""
    cleaned = (raw or "").strip()
    if not cleaned:
        return default
    m = _HHMM_RE.fullmatch(cleaned)
    if not m:
        logger.warning(
            "定时推送时间格式非法（期望 HH:MM），已回退默认 %02d:%02d",
            default[0],
            default[1],
        )
        return default
    return int(m.group(1)), int(m.group(2))


def discover_active_webhook_tenants(*, engine: Engine | None = None) -> list[str]:
    """经由受限 SECURITY DEFINER 函数在 FORCE RLS 下安全发现有启用订阅与活跃管理员的租户。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        rows = session.execute(
            text("SELECT tenant_id FROM fn_scheduler_list_active_webhook_tenants()")
        ).scalars()
        return [str(tid) for tid in rows if tid]


def discover_active_flywheel_tenants(*, engine: Engine | None = None) -> list[str]:
    """经由受限 SECURITY DEFINER 函数安全发现具备历史账单或快照的活跃非 demo 租户。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        rows = session.execute(
            text("SELECT tenant_id FROM fn_scheduler_list_flywheel_tenants()")
        ).scalars()
        return [str(tid) for tid in rows if tid]


class SchedulerRuntime:
    """FastAPI lifespan 托管的后台调度器状态机。"""

    def __init__(
        self,
        *,
        enabled: bool = False,
        engine: Engine | None = None,
        advisory_lock_key: int = SCHEDULER_ADVISORY_LOCK_KEY,
        morning_time: str | None = None,
        evening_time: str | None = None,
        http_client_factory: Any | None = None,
        digest_handler: Any | None = None,
        config_dir: Path | None = None,
    ) -> None:
        self._requested_enabled = bool(enabled)
        self._engine = engine
        self._lock_key = advisory_lock_key
        self._http_client_factory = http_client_factory
        self._digest_handler = digest_handler
        self._config_dir = config_dir
        self._webhook_lock = threading.Lock()
        self._morning_hm = parse_hhmm(
            morning_time if morning_time is not None else os.getenv("SMB_IM_MORNING_TIME"),
            default=(8, 30),
        )
        self._evening_hm = parse_hhmm(
            evening_time if evening_time is not None else os.getenv("SMB_IM_EVENING_TIME"),
            default=(20, 30),
        )
        self._lock = threading.Lock()
        self._lock_conn: Connection | None = None
        self._scheduler: BackgroundScheduler | None = None
        self._lock_held: bool = False
        self._disabled_reason: str = ""
        self._last_runs: dict[str, dict[str, Any]] = {}
        self._tenant_digests: dict[str, dict[str, dict[str, Any]]] = {}
        self._retry_stop = threading.Event()
        self._retry_thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            return bool(self._scheduler is not None and self._scheduler.running)

    @property
    def lock_held(self) -> bool:
        with self._lock:
            return self._lock_held

    def _effective_engine(self) -> Engine:
        return self._engine if self._engine is not None else app_engine()

    def _is_blocked_by_env(self) -> str | None:
        if not self._requested_enabled:
            return "disabled_by_default"
        if os.getenv("SMB_ENVIRONMENT", "").strip().lower() == "test":
            return "disabled_in_test_env"
        if os.getenv("SMB_DEMO_MODE") == "1":
            return "disabled_in_demo_mode"
        if os.getenv("SMB_SCHEDULER", "").strip().lower() in {"0", "off", "false"}:
            return "disabled_by_env"
        return None

    def _try_acquire_advisory_lock(self) -> str:
        """尝试以 AUTOCOMMIT 专用连接获取会话级咨询锁（消除常驻 idle in transaction）。

        返回状态：'acquired' | 'held_by_other' | 'db_error'。
        """
        eng = self._effective_engine()
        conn: Connection | None = None
        try:
            conn = eng.connect().execution_options(isolation_level="AUTOCOMMIT")
            acquired = bool(
                conn.execute(
                    text("SELECT pg_try_advisory_lock(:k)"),
                    {"k": self._lock_key},
                ).scalar()
            )
            if not acquired:
                conn.close()
                return "held_by_other"
            self._lock_conn = conn
            self._lock_held = True
            return "acquired"
        except SQLAlchemyError as exc:
            logger.warning(
                "调度器尝试获取数据库咨询锁失败（稍后将后台重试，不阻塞服务启动）：%s",
                type(exc).__name__,
            )
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            return "db_error"

    def _release_advisory_lock(self) -> None:
        conn = self._lock_conn
        self._lock_conn = None
        self._lock_held = False
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": self._lock_key})
            with contextlib.suppress(Exception):
                conn.close()

    def run_webhook_job(
        self,
        report_kind: str,
        *,
        respect_subscription_schedule: bool = False,
    ) -> dict[str, Any]:
        """触发期发现全部活跃租户并逐租户隔离执行早/晚报推送（加锁防同进程并发双发）。"""
        with self._webhook_lock:
            return self._run_webhook_job_locked(
                report_kind,
                respect_subscription_schedule=respect_subscription_schedule,
            )

    def _run_webhook_job_locked(
        self,
        report_kind: str,
        *,
        respect_subscription_schedule: bool = False,
    ) -> dict[str, Any]:
        now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
        today = now_sh.date()
        eng = self._effective_engine()
        job_id = (
            IM_MORNING_WEBHOOKS_JOB_ID
            if report_kind == "morning"
            else IM_EVENING_WEBHOOKS_JOB_ID
        )
        summary: dict[str, Any] = {
            "job_id": job_id,
            "report_kind": report_kind,
            "ran_at": now_sh.isoformat(),
            "tenants_count": 0,
            "sent_count": 0,
            "failed_count": 0,
            "blocked_count": 0,
            "zero_egress_blocked_tenants": 0,
            "skipped_idempotent_count": 0,
            "error_count": 0,
        }
        try:
            tenants = discover_active_webhook_tenants(engine=eng)
        except Exception as exc:
            logger.warning("调度器发现活跃租户失败：%s", type(exc).__name__)
            summary["error_count"] = 1
            with self._lock:
                self._last_runs[job_id] = summary
            return summary

        if not tenants:
            logger.info("调度器触发 %s：当前无启用群推送的活跃租户，跳过", report_kind)
            with self._lock:
                self._last_runs[job_id] = summary
            return summary

        summary["tenants_count"] = len(tenants)
        for tid in tenants:
            try:
                hc = self._http_client_factory() if self._http_client_factory else None
                try:
                    res = run_im_webhook_briefs_cycle(
                        tid,
                        report_kind=report_kind,
                        report_date=today,
                        engine=eng,
                        http_client=hc,
                        now_sh=now_sh,
                        respect_subscription_schedule=respect_subscription_schedule,
                        config_dir=self._config_dir,
                    )
                finally:
                    if hc is not None:
                        hc.close()
                summary["sent_count"] += int(res.get("sent_count", 0))
                summary["failed_count"] += int(res.get("failed_count", 0))
                if res.get("zero_egress_blocked"):
                    summary["zero_egress_blocked_tenants"] += 1
                    summary["blocked_count"] += max(1, int(res.get("blocked_count", 0)))
                else:
                    summary["blocked_count"] += int(res.get("blocked_count", 0))
                summary["skipped_idempotent_count"] += int(
                    res.get("skipped_idempotent_count", 0)
                )
            except Exception as exc:
                logger.warning(
                    "调度器推送 %s 发生租户级异常（已隔离）：%s",
                    report_kind,
                    type(exc).__name__,
                )
                summary["error_count"] += 1

        with self._lock:
            self._last_runs[job_id] = summary
        return summary

    def run_weekly_flywheel_job(self) -> dict[str, Any]:
        """每周定时触发：逐租户隔离执行 T+7/14/30 实绩回填与时间切分回测赛马（零自动改生产）。"""
        now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
        today = now_sh.date()
        eng = self._effective_engine()
        summary: dict[str, Any] = {
            "job_id": V2_WEEKLY_FLYWHEEL_JOB_ID,
            "ran_at": now_sh.isoformat(),
            "tenants_count": 0,
            "updated_outcomes_count": 0,
            "backtest_runs_count": 0,
            "new_proposals_count": 0,
            "error_count": 0,
            "auto_applied": False,
        }
        try:
            tenants = discover_active_flywheel_tenants(engine=eng)
        except Exception as exc:
            logger.warning("飞轮调度发现活跃租户失败：%s", type(exc).__name__)
            summary["error_count"] = 1
            with self._lock:
                self._last_runs[V2_WEEKLY_FLYWHEEL_JOB_ID] = summary
            return summary

        summary["tenants_count"] = len(tenants)
        for tid in tenants:
            try:
                res = run_weekly_flywheel_cycle(
                    tid, as_of_date=today, engine=eng, triggered_by="scheduler"
                )
                summary["updated_outcomes_count"] += int(
                    (res.get("backfill") or {}).get("updated_count", 0)
                )
                summary["backtest_runs_count"] += int(res.get("backtest_runs_count", 0))
                summary["new_proposals_count"] += int(res.get("new_proposals_count", 0))
            except Exception as exc:
                logger.warning("飞轮定时回测发生租户级异常（已隔离）：%s", type(exc).__name__)
                summary["error_count"] += 1

        with self._lock:
            self._last_runs[V2_WEEKLY_FLYWHEEL_JOB_ID] = summary
        return summary

    def _discover_operational_tenants(self, eng: Engine) -> list[str]:
        return discover_active_flywheel_tenants(engine=eng)

    def run_daily_patrol_job(self) -> dict[str, Any]:
        """每日巡检触发：扫描非 demo 活跃租户并落库信号（BL-09）。"""
        now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
        today = now_sh.date()
        eng = self._effective_engine()
        summary: dict[str, Any] = {
            "job_id": V2_PATROL_JOB_ID,
            "ran_at": now_sh.isoformat(),
            "tenants_count": 0,
            "upserted_signal_count": 0,
            "error_count": 0,
        }
        try:
            tenants = self._discover_operational_tenants(eng)
        except Exception as exc:
            logger.warning("日巡检发现活跃租户失败：%s", type(exc).__name__)
            summary["error_count"] = 1
            with self._lock:
                self._last_runs[V2_PATROL_JOB_ID] = summary
            return summary
        summary["tenants_count"] = len(tenants)
        for tid in tenants:
            try:
                res = run_v2_daily_patrol_cycle(
                    tid,
                    today,
                    patrol_user_id="scheduler",
                    patrol_role="admin",
                    engine=eng,
                )
                summary["upserted_signal_count"] += len(res.get("upserted_signal_ids") or [])
            except Exception as exc:
                logger.warning("日巡检租户级异常（已隔离）：%s", type(exc).__name__)
                summary["error_count"] += 1
        with self._lock:
            self._last_runs[V2_PATROL_JOB_ID] = summary
        return summary

    def _dispatch_digest(self, job_id: str, tenant_id: str, payload: dict[str, Any]) -> None:
        if self._digest_handler is not None:
            self._digest_handler(job_id, tenant_id, payload)

    def run_weekly_brief_job(self) -> dict[str, Any]:
        """每周一简报触发：逐租户生成确定性周报摘要，按租户隔离留存摘要供看板/回调消费（BL-09）。"""
        now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
        today = now_sh.date()
        eng = self._effective_engine()
        summary: dict[str, Any] = {
            "job_id": V2_WEEKLY_BRIEF_JOB_ID,
            "ran_at": now_sh.isoformat(),
            "tenants_count": 0,
            "completed_count": 0,
            "error_count": 0,
        }
        try:
            tenants = self._discover_operational_tenants(eng)
        except Exception as exc:
            logger.warning("周报调度发现活跃租户失败：%s", type(exc).__name__)
            summary["error_count"] = 1
            with self._lock:
                self._last_runs[V2_WEEKLY_BRIEF_JOB_ID] = summary
            return summary
        summary["tenants_count"] = len(tenants)
        for tid in tenants:
            try:
                # 仅无锁时返回 (None, None)；若锁文件存在却损坏/篡改，
                # 必须 Fail-Closed 阻断本租户调度，严禁静默降级为无锁默认阈值并推送错报！
                rt, _used = resolve_tenant_v2_runtime(self._config_dir, tid)
                with rls_session(tid, "scheduler", "admin", engine=eng, read_only=True) as ro_s:
                    brief = build_v2_weekly_brief(ro_s, tid, today, v2_runtime=rt)
                actions_s = brief.get("actions_summary") or {}
                dirty_s = brief.get("master_dirty_summary") or {}
                exp_s = brief.get("near_expiry_summary") or {}
                compact = {
                    "kind": brief.get("kind"),
                    "as_of_date": brief.get("as_of_date"),
                    "active_actions": int(actions_s.get("active_count", 0)),
                    "overdue_actions": int(actions_s.get("overdue_count", 0)),
                    "verified_closed_7d": int(actions_s.get("verified_closed_7d", 0)),
                    "blocking_dirty_count": int(dirty_s.get("blocking_count", 0)),
                    "near_expiry_sellable_count": int(exp_s.get("sellable_batch_count", 0)),
                    "v2_lock_applied": bool(rt is not None),
                }
                with self._lock:
                    self._tenant_digests.setdefault(tid, {})[V2_WEEKLY_BRIEF_JOB_ID] = compact
                self._dispatch_digest(V2_WEEKLY_BRIEF_JOB_ID, tid, brief)
                summary["completed_count"] += 1
            except Exception as exc:
                logger.warning("周报调度租户级异常（已隔离）：%s", type(exc).__name__)
                summary["error_count"] += 1
        with self._lock:
            self._last_runs[V2_WEEKLY_BRIEF_JOB_ID] = summary
        return summary

    def run_monthly_review_job(self) -> dict[str, Any]:
        """每月 1 日月度复盘：自动取上月 vs 上上月，按租户隔离留存结论与回调分发（BL-09）。"""
        now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
        today = now_sh.date()
        cur_end = today.replace(day=1) - timedelta(days=1)
        base_end = cur_end.replace(day=1) - timedelta(days=1)
        cur_period = f"{cur_end.year:04d}-{cur_end.month:02d}"
        base_period = f"{base_end.year:04d}-{base_end.month:02d}"
        eng = self._effective_engine()
        summary: dict[str, Any] = {
            "job_id": V2_MONTHLY_REVIEW_JOB_ID,
            "ran_at": now_sh.isoformat(),
            "baseline_period": base_period,
            "current_period": cur_period,
            "tenants_count": 0,
            "completed_count": 0,
            "error_count": 0,
        }
        try:
            tenants = self._discover_operational_tenants(eng)
        except Exception as exc:
            logger.warning("月度复盘发现活跃租户失败：%s", type(exc).__name__)
            summary["error_count"] = 1
            with self._lock:
                self._last_runs[V2_MONTHLY_REVIEW_JOB_ID] = summary
            return summary
        summary["tenants_count"] = len(tenants)
        for tid in tenants:
            try:
                # 若锁文件存在却损坏/篡改，Fail-Closed 隔离本租户并记录错误，不以无锁口径推送错报
                rt, _used = resolve_tenant_v2_runtime(self._config_dir, tid)
                with rls_session(tid, "scheduler", "admin", engine=eng, read_only=True) as ro_s:
                    rev = build_v2_monthly_close_review(
                        ro_s,
                        tid,
                        baseline_period=base_period,
                        current_period=cur_period,
                        v2_runtime=rt,
                    )
                wf = rev.get("gross_margin_waterfall") or {}
                vc = rev.get("voucher_conservation_summary") or {}
                compact = {
                    "kind": rev.get("kind"),
                    "baseline_period": base_period,
                    "current_period": cur_period,
                    "waterfall_computable": bool(wf.get("computable")),
                    "imbalanced_vouchers": int(vc.get("imbalanced_count", 0)),
                    "v2_lock_applied": bool(rt is not None),
                }
                with self._lock:
                    self._tenant_digests.setdefault(tid, {})[V2_MONTHLY_REVIEW_JOB_ID] = compact
                self._dispatch_digest(V2_MONTHLY_REVIEW_JOB_ID, tid, rev)
                summary["completed_count"] += 1
            except Exception as exc:
                logger.warning("月度复盘租户级异常（已隔离）：%s", type(exc).__name__)
                summary["error_count"] += 1
        with self._lock:
            self._last_runs[V2_MONTHLY_REVIEW_JOB_ID] = summary
        return summary

    def run_evening_fallback_job(self) -> dict[str, Any]:
        """每日 21:17 晚间未同步兜底巡检，按租户隔离留存小结文本并支持回调发送（BL-09）。"""
        now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
        today = now_sh.date()
        eng = self._effective_engine()
        summary: dict[str, Any] = {
            "job_id": "evening_fallback",
            "ran_at": now_sh.isoformat(),
            "tenants_count": 0,
            "completed_count": 0,
            "error_count": 0,
        }
        try:
            tenants = self._discover_operational_tenants(eng)
        except Exception as exc:
            logger.warning("晚间兜底发现活跃租户失败：%s", type(exc).__name__)
            summary["error_count"] = 1
            with self._lock:
                self._last_runs["evening_fallback"] = summary
            return summary
        summary["tenants_count"] = len(tenants)
        for tid in tenants:
            try:
                with rls_session(tid, "scheduler", "admin", engine=eng, read_only=True) as ro_s:
                    res = on_sync_completed(ro_s, tid, today, cutoff_at=now_sh.isoformat())
                res_text = str(res.get("text") or "")
                compact = {
                    "kind": res.get("kind"),
                    "as_of_date": today.isoformat(),
                    "text": res_text,
                    "text_length": len(res_text),
                    "has_text": bool(res_text),
                }
                with self._lock:
                    self._tenant_digests.setdefault(tid, {})["evening_fallback"] = compact
                self._dispatch_digest("evening_fallback", tid, res)
                summary["completed_count"] += 1
            except Exception as exc:
                logger.warning("晚间兜底租户级异常（已隔离）：%s", type(exc).__name__)
                summary["error_count"] += 1
        with self._lock:
            self._last_runs["evening_fallback"] = summary
        return summary

    def run_webhook_schedule_tick_job(self) -> dict[str, Any]:
        """每 5 分钟轮询各租户订阅自定义 morning_time / evening_time 到点即发并同日幂等去重。"""
        morning = self.run_webhook_job("morning", respect_subscription_schedule=True)
        evening = self.run_webhook_job("evening", respect_subscription_schedule=True)
        return {"morning": morning, "evening": evening}

    def _schedule_boot_retry_locked(self) -> None:
        if self._retry_thread is not None and self._retry_thread.is_alive():
            return
        self._retry_stop.clear()

        def _retry_loop() -> None:
            for delay in (3.0, 6.0, 12.0, 20.0, 30.0):
                if self._retry_stop.wait(delay):
                    return
                if self.start(allow_retry=False):
                    return

        t = threading.Thread(target=_retry_loop, name="smb-scheduler-retry", daemon=True)
        self._retry_thread = t
        t.start()

    def run_telemetry_purge_job(self) -> dict[str, Any]:
        """每日清理过期遥测事件（逐租户 RLS 隔离执行）。"""
        now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
        eng = self._effective_engine()
        res = run_telemetry_purge_cycle(engine=eng)
        summary = {"job_id": TELEMETRY_PURGE_JOB_ID, "ran_at": now_sh.isoformat(), **res}
        with self._lock:
            self._last_runs[TELEMETRY_PURGE_JOB_ID] = summary
        return summary

    def start(self, *, allow_retry: bool = True) -> bool:
        """按安全边界与 PG 咨询锁条件启动后台调度器；库未就绪时后台有限重试，绝不拖垮 Web 启动。"""
        with self._lock:
            if self._scheduler is not None and self._scheduler.running:
                return True
            blocked = self._is_blocked_by_env()
            if blocked is not None:
                self._disabled_reason = blocked
                return False
            lock_state = self._try_acquire_advisory_lock()
            if lock_state == "held_by_other":
                self._disabled_reason = "lock_held_by_another_worker"
                logger.info(
                    "未获取到调度器数据库咨询锁（已有其他 worker 持锁），本进程跳过启动"
                )
                return False
            if lock_state != "acquired":
                self._disabled_reason = "db_not_ready_retrying" if allow_retry else "db_not_ready"
                if allow_retry:
                    self._schedule_boot_retry_locked()
                return False

            sched = create_scheduler(
                evening_fallback=self.run_evening_fallback_job,
                v2_patrol=self.run_daily_patrol_job,
                v2_weekly_brief=self.run_weekly_brief_job,
                v2_weekly_flywheel=self.run_weekly_flywheel_job,
                v2_monthly_review=self.run_monthly_review_job,
                im_morning_webhooks=lambda: self.run_webhook_job(
                    "morning", respect_subscription_schedule=True
                ),
                im_morning_hour=self._morning_hm[0],
                im_morning_minute=self._morning_hm[1],
                im_evening_webhooks=lambda: self.run_webhook_job(
                    "evening", respect_subscription_schedule=True
                ),
                im_evening_hour=self._evening_hm[0],
                im_evening_minute=self._evening_hm[1],
                telemetry_purge=self.run_telemetry_purge_job,
            )
            sched.add_job(
                self.run_webhook_schedule_tick_job,
                "cron",
                minute="*/5",
                id="im_webhook_schedule_tick",
                replace_existing=True,
                misfire_grace_time=300,
                coalesce=True,
                max_instances=1,
            )
            sched.start()
            self._scheduler = sched
            self._disabled_reason = ""
            logger.info(
                "啄客AI 后台定时调度器已启动（早报 %02d:%02d / 晚报 %02d:%02d Asia/Shanghai）",
                self._morning_hm[0],
                self._morning_hm[1],
                self._evening_hm[0],
                self._evening_hm[1],
            )
            return True

    def shutdown(self) -> None:
        self._retry_stop.set()
        with self._lock:
            sched = self._scheduler
            self._scheduler = None
            if sched is not None:
                with contextlib.suppress(Exception):
                    sched.shutdown(wait=False)
            self._release_advisory_lock()

    def get_tenant_digests(self, tenant_id: str) -> dict[str, dict[str, Any]]:
        """返回指定单租户的定时摘要（严禁跨租户混排泄漏）。"""
        with self._lock:
            return {k: dict(v) for k, v in self._tenant_digests.get(tenant_id, {}).items()}

    def status_snapshot(self, *, tenant_id: str | None = None) -> dict[str, Any]:
        """返回安全脱敏的调度器状态（仅限 boss/admin，零 URL、零跨租户明细）。"""
        with self._lock:
            running = bool(self._scheduler is not None and self._scheduler.running)
            next_runs: dict[str, str | None] = {}
            if self._scheduler is not None:
                for job in self._scheduler.get_jobs():
                    nrt = getattr(job, "next_run_time", None)
                    next_runs[job.id] = nrt.isoformat() if nrt is not None else None
            out: dict[str, Any] = {
                "enabled": self._requested_enabled and self._is_blocked_by_env() is None,
                "running": running,
                "lock_held": self._lock_held,
                "disabled_reason": self._disabled_reason or None,
                "morning_time": f"{self._morning_hm[0]:02d}:{self._morning_hm[1]:02d}",
                "evening_time": f"{self._evening_hm[0]:02d}:{self._evening_hm[1]:02d}",
                "timezone": "Asia/Shanghai",
                "next_runs": next_runs,
                "last_runs": {k: dict(v) for k, v in self._last_runs.items()},
            }
            if tenant_id is not None:
                out["tenant_digests"] = {
                    k: dict(v) for k, v in self._tenant_digests.get(tenant_id, {}).items()
                }
            return out
