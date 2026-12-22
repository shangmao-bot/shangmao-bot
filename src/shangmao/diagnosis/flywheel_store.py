"""阶段 4：商贸Bot 持续回测自学习飞轮持久化与自动进化闭环引擎。

核心设计铁律（100% 遵循全仓安全红线与诚实口径）：
1. 严格 FORCE RLS 与最小权限：
   - 仅 boss/admin/finance/ops 可运行客观实绩回填、时间切分回测赛马与查看进化签认卡；
   - 仅 boss/admin 可签认升级、驳回提案、执行一键回滚或导出脱敏知识库回流包；
   - sales 仅可读写本人触发的非财务/人效类快照与反馈，绝不触碰回测与提案表。
2. 零自动改生产：
   - 所有阈值调优、错题案例与新工具孵化提案一律落为 status='pending_human_promotion' 且
     auto_applied=False（Python 与 PostgreSQL CHECK 约束双重锁死）；
   - 必须通过严格时间切分回测（observation_date <= cutoff_date < outcome_date）+ 四道门禁 +
     老板显式签认方可晋级生效，并保留上一版本一键回滚锚点。
3. 零未来信息泄露与零空样本假通过：
   - T+7/14/30 实绩回填仅查询 observation_date 之后的真实 ERP 单据；
   - 回测样本不足一律标为 insufficient_data / blocked_insufficient_data，绝不伪造提升。
4. 跨端回流零敏感信息：
   - 导出给「新经销公司知识库」母库的同步包强制去除客户真名、金额、价格与个人联系方式。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import contains_sensitive_sales_keys
from shangmao.diagnosis.flywheel import (
    _PII_RE,
    DiagnosisSnapshot,
    FeedbackDecision,
    FeedbackRecord,
    OutcomeStatus,
    TimeSplitBacktestItem,
    ToolIncubationProposal,
    _scrub_blindspot_text,
    build_snapshot_from_report,
    evaluate_promotion_gate,
    run_time_split_backtest,
    synthesize_candidate_learning,
    synthesize_tool_incubation_proposals,
)
from shangmao.diagnosis.learning_evidence import (
    CASES,
    EVALUATION_VERSION,
    THRESHOLD,
    LearningRun,
    fingerprint,
    latest_run,
    learning_windows,
    ledger_version,
    lock_learning,
)
from shangmao.diagnosis.models import DiagnosisReport
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.reconcile.snapshots import balance_snapshot, customer_ar

FLYWHEEL_STAFF_ROLES: frozenset[str] = frozenset({"boss", "admin", "finance", "ops"})
BOSS_APPROVAL_ROLES: frozenset[str] = frozenset({"boss", "admin"})
_VALID_DECISIONS: frozenset[str] = frozenset({"adopted", "reclassified", "dismissed"})
_STAFF_ONLY_SKILLS: frozenset[str] = frozenset(
    {"sales_org_incentive_supply_diag", "credit_fueled_growth_or_stuffing"}
)
_BUMP_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _today_shanghai() -> date:
    return datetime.now(_SHANGHAI_TZ).date()


@dataclass(frozen=True)
class ActiveSkillPolicy:
    """租户当前已签认生效的诊断技能策略参数与回滚锚点。"""

    skill_id: str
    version: str
    params: dict[str, Any]
    rollback_to_version: str | None = None
    approved_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "version": self.version,
            "params": dict(self.params),
            "rollback_to_version": self.rollback_to_version,
            "approved_by": self.approved_by,
        }


def _bump_minor_version(ver: str) -> str:
    m = _BUMP_RE.fullmatch((ver or "").strip())
    if not m:
        return "1.1.0"
    return f"{int(m.group(1))}.{int(m.group(2)) + 1}.0"


def _next_policy_version(session: Session, tenant_id: str, skill: str, base: str) -> str:
    """回滚只改变生效版本。已签认的版本号和原始提案关联永不复用。"""
    used = set(
        session.scalars(
            text(
                "SELECT version FROM diag_skill_policy_versions"
                " WHERE tenant_id=:t AND skill_id=:skill"
            ),
            {"t": tenant_id, "skill": skill},
        )
    )
    target = _bump_minor_version(base)
    while target in used:
        target = _bump_minor_version(target)
    return target


def _clamp_decimal(raw: Any, *, default: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    if raw is None:
        return default
    try:
        val = Decimal(str(raw))
    except Exception:
        return default
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def _clamp_int(raw: Any, *, default: int, lo: int, hi: int) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def load_active_skill_policy_db(
    session: Session,
    tenant_id: str,
    skill_id: str,
) -> ActiveSkillPolicy:
    """读取当前租户某技能已由老板签认生效的参数版本（无签认记录时回落默认 1.0.0）。"""
    row = (
        session.execute(
            text(
                """
                SELECT version, params_json, rollback_to_version, approved_by
                FROM diag_skill_policy_versions
                WHERE tenant_id = :t AND skill_id = :sid AND is_active = TRUE
                LIMIT 1
                """
            ),
            {"t": tenant_id, "sid": skill_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        return ActiveSkillPolicy(skill_id=skill_id, version="1.0.0", params={})
    raw_params = row["params_json"]
    params = dict(raw_params) if isinstance(raw_params, dict) else {}
    return ActiveSkillPolicy(
        skill_id=skill_id,
        version=str(row["version"]),
        params=params,
        rollback_to_version=(
            str(row["rollback_to_version"]) if row["rollback_to_version"] else None
        ),
        approved_by=str(row["approved_by"]) if row["approved_by"] else None,
    )


def record_diagnosis_snapshot_db(
    session: Session,
    tenant_id: str,
    report: DiagnosisReport,
    *,
    observation_date: date,
    created_by: str,
    created_by_role: str,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """将一次机制诊断报告持久化为不可变快照（幂等写入，严守 RLS）。"""
    if created_by_role == "sales" and report.skill_id in _STAFF_ONLY_SKILLS:
        raise PermissionError(f"403: 业务员岗位无权写入 {report.skill_id} 诊断快照")

    snap = build_snapshot_from_report(
        report,
        as_of_date=observation_date,
        snapshot_id=snapshot_id,
    )
    # 仅留存非 PII 的确定性数值基线（供后续 T+7/14/30 实绩客观对比）
    baseline_metrics: dict[str, Any] = {}
    for k in (
        "store_baseline_orders",
        "store_current_orders",
        "historical_purchase_count",
        "days_since_last_purchase",
        "ar_balance_cents",
        "latest_ar_balance_cents",
        "current_sales_cents",
        "period_payment_cents",
        "period_return_cents",
        "period_payments_cents",
        "period_returns_cents",
    ):
        val = report.extra_verifier_facts.get(k)
        if val is not None:
            norm_k = (
                "period_payment_cents"
                if k == "period_payments_cents"
                else ("period_return_cents" if k == "period_returns_cents" else k)
            )
            baseline_metrics[norm_k] = str(val) if isinstance(val, Decimal) else val

    session.execute(
        text(
            """
            INSERT INTO diag_snapshots (
                tenant_id, snapshot_id, skill_id, skill_version, case_id,
                store_canonical_key, canonical_sku, observation_date,
                fault_stage, recommended_action, judgment_status,
                stage_vector_json, channel_pattern, evidence_fingerprint,
                data_authenticity, baseline_metrics_json, created_by, created_by_role
            )
            VALUES (
                :t, :sid, :sk, :sv, :cid,
                :sck, :sku, :obs,
                :fs, :ra, :js,
                CAST(:svj AS jsonb), :cp, :efp,
                :da, CAST(:bmj AS jsonb), :cb, :cbr
            )
            ON CONFLICT (tenant_id, snapshot_id) DO NOTHING
            """
        ),
        {
            "t": tenant_id,
            "sid": snap.snapshot_id,
            "sk": snap.skill_id,
            "sv": snap.skill_version,
            "cid": snap.case_id,
            "sck": report.grain.store_canonical_key,
            "sku": report.grain.canonical_sku or "PORTFOLIO-ALL",
            "obs": snap.as_of_date,
            "fs": snap.predicted_fault_stage,
            "ra": snap.predicted_action_kind,
            "js": snap.predicted_status,
            "svj": json.dumps(snap.stage_vector, ensure_ascii=False),
            "cp": snap.channel_pattern,
            "efp": snap.evidence_sha256,
            "da": snap.data_authenticity,
            "bmj": json.dumps(baseline_metrics, ensure_ascii=False),
            "cb": created_by,
            "cbr": created_by_role,
        },
    )
    return {
        "snapshot_id": snap.snapshot_id,
        "skill_id": snap.skill_id,
        "skill_version": snap.skill_version,
        "store_canonical_key": report.grain.store_canonical_key,
        "observation_date": snap.as_of_date.isoformat(),
        "fault_stage": snap.predicted_fault_stage,
        "evidence_fingerprint": snap.evidence_sha256,
    }


def submit_diagnosis_feedback_db(
    session: Session,
    tenant_id: str,
    *,
    snapshot_id: str,
    actor_id: str,
    actor_role: str,
    decision: FeedbackDecision,
    feedback_date: date,
    actual_fault_stage: str = "",
    actual_reason: str = "",
    feedback_id: str | None = None,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """提交一线三态反馈（adopted / reclassified / dismissed），自动防空话与脱敏校验。"""
    if decision not in _VALID_DECISIONS:
        raise ValueError(f"非法反馈状态: {decision!r}，仅支持 adopted / reclassified / dismissed")
    max_feedback_date = as_of_date if as_of_date is not None else _today_shanghai()
    if feedback_date > max_feedback_date:
        raise ValueError(
            f"反馈日期 {feedback_date.isoformat()} 不得晚于当前业务日/上界日期 "
            f"{max_feedback_date.isoformat()}"
        )

    snap_row = (
        session.execute(
            text(
                """
                SELECT snapshot_id, skill_id, observation_date
                FROM diag_snapshots
                WHERE tenant_id = :t AND snapshot_id = :sid
                LIMIT 1
                """
            ),
            {"t": tenant_id, "sid": snapshot_id},
        )
        .mappings()
        .first()
    )
    if snap_row is None:
        raise LookupError(f"未找到可见诊断快照 {snapshot_id!r}")

    obs_date: date = snap_row["observation_date"]
    if feedback_date < obs_date:
        raise ValueError("反馈日期不得早于诊断快照观测日期")

    clean_stage = actual_fault_stage.strip()
    clean_reason = actual_reason.strip()
    if decision == "reclassified" and (not clean_stage or not clean_reason):
        raise ValueError("改判反馈（reclassified）必须填写实际卡点（支持中文短语）与具体原因")
    if decision == "dismissed" and not clean_reason:
        raise ValueError("忽略反馈（dismissed）必须简述忽略原因，禁止空白提交")

    if clean_reason and not lint_media_fluff(clean_reason).ok:
        raise ValueError("反馈原因包含违禁媒体空话，请填写一线可核实的客观业务事实")

    # 脱敏入库（保留原始是否命中 PII 的提示供审计，但绝不把明文手机号/金额写死进学习语料）
    pii_scrubbed = bool(_PII_RE.search(clean_reason) or _PII_RE.search(clean_stage))
    safe_stage = _scrub_blindspot_text(clean_stage)[:80] if clean_stage else ""
    safe_reason = _scrub_blindspot_text(clean_reason)[:400] if clean_reason else ""

    fb_id = (feedback_id or "").strip()
    if not fb_id:
        digest = hashlib.sha256(
            f"{tenant_id}|{snapshot_id}|{actor_id}|{decision}|{feedback_date.isoformat()}|{safe_stage}".encode()
        ).hexdigest()[:12]
        fb_id = f"FB-{digest}"

    # 改判发生于观测日后立即标 false_positive 供时间切分学习；否则待 T+7/14/30 回填
    init_outcome: OutcomeStatus = "pending"
    init_outcome_date: date | None = None
    if decision == "reclassified" and feedback_date > obs_date:
        init_outcome = "false_positive"
        init_outcome_date = feedback_date

    session.execute(
        text(
            """
            INSERT INTO diag_feedbacks (
                tenant_id, feedback_id, snapshot_id, actor_id, actor_role,
                feedback_date, decision, actual_fault_stage, actual_reason,
                outcome_status, outcome_date, outcome_auto_filled
            )
            VALUES (
                :t, :fid, :sid, :aid, :arole,
                :fdate, :dec, :afs, :ar,
                :ost, :odt, FALSE
            )
            ON CONFLICT (tenant_id, feedback_id) DO NOTHING
            """
        ),
        {
            "t": tenant_id,
            "fid": fb_id,
            "sid": snapshot_id,
            "aid": actor_id,
            "arole": actor_role,
            "fdate": feedback_date,
            "dec": decision,
            "afs": safe_stage,
            "ar": safe_reason,
            "ost": init_outcome,
            "odt": init_outcome_date,
        },
    )
    return {
        "feedback_id": fb_id,
        "snapshot_id": snapshot_id,
        "skill_id": str(snap_row["skill_id"]),
        "decision": decision,
        "actual_fault_stage": safe_stage,
        "actual_reason": safe_reason,
        "outcome_status": init_outcome,
        "pii_scrubbed": pii_scrubbed,
    }


def _resolve_store_cids_quiet(
    session: Session, tenant_id: str, store_key: str
) -> list[int]:
    rows = session.execute(
        text(
            """
            SELECT customer_id FROM v_canonical_customers
            WHERE tenant_id = :t
              AND (canonical_key = :k OR external_code = :k)
            """
        ),
        {"t": tenant_id, "k": store_key},
    ).scalars().all()
    return [int(x) for x in rows]


def backfill_diagnosis_outcomes_db(
    session: Session,
    tenant_id: str,
    *,
    as_of_date: date,
    role: str = "boss",
) -> dict[str, Any]:
    """按严格时间切分（outcome_date > observation_date）从 ERP 真实单据自动回填 T+7/14/30 实绩。

    K06 口径：区分「历史判断是否准确」与「采纳后是否改善」——采纳（adopted）的改善窗口以
    可核实的执行时点起算，仅有采纳记录时以采纳时间（feedback_date）为下限，绝不把采纳前的
    单据记成采纳后的改善；观察窗未被完整数据覆盖时保留 pending 待核；证据单号与证据日期
    必须取自同一行单据。
    """
    if role not in FLYWHEEL_STAFF_ROLES:
        raise PermissionError(f"403: 岗位 {role} 无权执行 T+7/14/30 客观实绩回填")

    pending_rows = (
        session.execute(
            text(
                """
                SELECT f.feedback_id, f.snapshot_id, f.decision, f.feedback_date,
                       s.skill_id, s.store_canonical_key, s.canonical_sku,
                       s.observation_date, s.baseline_metrics_json
                FROM diag_feedbacks f
                JOIN diag_snapshots s
                  ON s.tenant_id = f.tenant_id AND s.snapshot_id = f.snapshot_id
                WHERE f.tenant_id = :t
                  AND f.outcome_status = 'pending'
                  AND s.observation_date <= :cutoff
                  AND f.feedback_date <= :as_of
                ORDER BY s.observation_date ASC, f.id ASC
                """
            ),
            {
                "t": tenant_id,
                "cutoff": as_of_date - timedelta(days=7),
                "as_of": as_of_date,
            },
        )
        .mappings()
        .all()
    )

    updated_count = 0
    improved_count = 0
    no_change_count = 0
    false_positive_count = 0
    still_pending_count = 0
    details: list[dict[str, Any]] = []

    for r in pending_rows:
        obs_date: date = r["observation_date"]
        skill_id = str(r["skill_id"])
        decision = str(r["decision"])

        # K06：采纳（adopted）的改善窗口以可核实的执行时点起算，仅有采纳记录时以采纳时间
        # （feedback_date）为下限；其余决策按观测日开窗，复核的是历史判断本身是否准确。
        outcome_start = (
            max(obs_date, r["feedback_date"]) if decision == "adopted" else obs_date
        )
        elapsed = (as_of_date - outcome_start).days
        horizon = 30 if elapsed >= 30 else (14 if elapsed >= 14 else 7)
        win_end = min(as_of_date, outcome_start + timedelta(days=horizon))
        if elapsed < 7 or win_end <= outcome_start:
            # 观察窗尚未被完整数据覆盖：保留待核，等窗口覆盖后再算，绝不拿旧数据凑数。
            still_pending_count += 1
            continue

        cids = _resolve_store_cids_quiet(session, tenant_id, str(r["store_canonical_key"]))
        if not cids:
            still_pending_count += 1
            continue

        sku = str(r["canonical_sku"] or "")
        baseline_m = (
            dict(r["baseline_metrics_json"])
            if isinstance(r["baseline_metrics_json"], dict)
            else {}
        )

        # 严格只查 outcome_start 之后的真实确认订单与收款（绝不偷看之前数据；adopted 以采纳
        # 时间为下限）。证据单号与证据日期取自同一行，避免最大单号与最大日期错配。
        ord_row = (
            session.execute(
                text(
                    """
                    WITH rev_order AS (
                        SELECT rv.original_doc_id,
                               COALESCE(
                                   SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                            THEN rl.base_qty ELSE 0 END),
                                   0
                               ) AS rev_qty,
                               BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                        FROM std_sales_orders rv
                        LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                        WHERE rv.tenant_id = :t AND rv.is_reversal AND rv.order_status = 'confirmed'
                          AND rv.original_doc_id IS NOT NULL AND rv.business_date <= :d1
                        GROUP BY rv.original_doc_id
                    ),
                    orig AS (
                        SELECT o.order_id, o.doc_no, o.business_date,
                               SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                                   AS orig_qty
                        FROM std_sales_orders o
                        JOIN std_sales_order_lines l ON l.order_id = o.order_id
                        WHERE o.tenant_id = :t
                          AND o.order_status = 'confirmed'
                          AND NOT o.is_reversal
                          AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:cids)
                          AND o.business_date > :d0 AND o.business_date <= :d1
                        GROUP BY o.order_id, o.doc_no, o.business_date
                    )
                    SELECT COUNT(*) AS cnt,
                           (ARRAY_AGG(o.doc_no ORDER BY o.business_date DESC, o.order_id DESC))[1]
                               AS last_doc,
                           MAX(o.business_date) AS last_date
                    FROM orig o
                    LEFT JOIN rev_order rv ON rv.original_doc_id = o.order_id
                    WHERE o.orig_qty > 0
                      AND NOT COALESCE(rv.has_header_rev, FALSE)
                      AND COALESCE(rv.rev_qty, 0) < o.orig_qty
                    """
                ),
                {"t": tenant_id, "cids": cids, "d0": outcome_start, "d1": win_end},
            )
            .mappings()
            .one()
        )
        post_orders = int(ord_row["cnt"] or 0)
        post_order_doc = str(ord_row["last_doc"]) if ord_row["last_doc"] else ""
        post_order_date: date | None = ord_row["last_date"]

        pay_row = (
            session.execute(
                text(
                    """
                    SELECT COALESCE(SUM(p.amount_cents), 0) AS amt,
                           (ARRAY_AGG(p.doc_no ORDER BY p.business_date DESC, p.doc_no DESC))[1]
                               AS last_doc,
                           MAX(p.business_date) AS last_date
                    FROM std_payments p
                    WHERE p.tenant_id = :t
                      AND p.customer_id = ANY(:cids)
                      AND p.business_date > :d0 AND p.business_date <= :d1
                    """
                ),
                {"t": tenant_id, "cids": cids, "d0": outcome_start, "d1": win_end},
            )
            .mappings()
            .one()
        )
        post_pay_cents = int(pay_row["amt"] or 0)
        post_pay_doc = str(pay_row["last_doc"]) if pay_row["last_doc"] else ""
        post_pay_date: date | None = pay_row["last_date"]

        sku_orders = 0
        sku_doc = ""
        sku_date: date | None = None
        if skill_id == "sellable_not_sold_whitespace" and sku and sku != "PORTFOLIO-ALL":
            sku_row = (
                session.execute(
                    text(
                        """
                        WITH rev_order AS (
                            SELECT rv.original_doc_id,
                                   COALESCE(
                                       SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                                THEN rl.base_qty ELSE 0 END),
                                       0
                                   ) AS rev_qty,
                                   COALESCE(
                                       SUM(CASE WHEN rl.line_id IS NOT NULL
                                                 AND NOT rl.is_free_gift AND p.sku = :sku
                                                THEN rl.base_qty ELSE 0 END),
                                       0
                                   ) AS rev_sku_qty,
                                   BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                            FROM std_sales_orders rv
                            LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                            LEFT JOIN std_products p ON p.product_id = rl.product_id
                            WHERE rv.tenant_id = :t AND rv.is_reversal
                              AND rv.order_status = 'confirmed'
                              AND rv.original_doc_id IS NOT NULL
                              AND rv.business_date <= :d1
                            GROUP BY rv.original_doc_id
                        ),
                        orig AS (
                            SELECT o.order_id, o.doc_no, o.business_date,
                                   SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                                       AS orig_qty,
                                   SUM(CASE WHEN NOT l.is_free_gift AND p.sku = :sku
                                            THEN l.base_qty ELSE 0 END) AS orig_sku_qty
                            FROM std_sales_orders o
                            JOIN std_sales_order_lines l ON l.order_id = o.order_id
                            JOIN std_products p ON p.product_id = l.product_id
                            WHERE o.tenant_id = :t
                              AND o.order_status = 'confirmed'
                              AND NOT o.is_reversal
                              AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:cids)
                              AND o.business_date > :d0 AND o.business_date <= :d1
                            GROUP BY o.order_id, o.doc_no, o.business_date
                        )
                        SELECT COUNT(*) AS cnt,
                               (ARRAY_AGG(o.doc_no ORDER BY
                                   o.business_date DESC, o.order_id DESC))[1] AS last_doc,
                               MAX(o.business_date) AS last_date
                        FROM orig o
                        LEFT JOIN rev_order rv ON rv.original_doc_id = o.order_id
                        WHERE o.orig_qty > 0
                          AND NOT COALESCE(rv.has_header_rev, FALSE)
                          AND COALESCE(rv.rev_qty, 0) < o.orig_qty
                          AND o.orig_sku_qty > 0
                          AND COALESCE(rv.rev_sku_qty, 0) < o.orig_sku_qty
                        """
                    ),
                    {
                        "t": tenant_id,
                        "cids": cids,
                        "sku": sku,
                        "d0": outcome_start,
                        "d1": win_end,
                    },
                )
                .mappings()
                .one()
            )
            sku_orders = int(sku_row["cnt"] or 0)
            sku_doc = str(sku_row["last_doc"]) if sku_row["last_doc"] else ""
            sku_date = sku_row["last_date"]

        ar_dropped = False
        ar_snap_date: date | None = None
        base_ar_raw = baseline_m.get("ar_balance_cents") or baseline_m.get(
            "latest_ar_balance_cents"
        )
        if base_ar_raw is not None:
            ar_row = customer_ar(session, tenant_id, cids, win_end)
            if (
                ar_row is not None
                and ar_row["snapshot_date"] > outcome_start
                and balance_snapshot(session, tenant_id, win_end).current is not None
                and int(ar_row["bal"]) < int(base_ar_raw)
            ):
                ar_dropped = True
                ar_snap_date = ar_row["snapshot_date"]

        new_status: OutcomeStatus | None = None
        ev_ref = ""
        ev_date: date = win_end

        if decision == "reclassified":
            new_status = "false_positive"
            ev_ref = f"reclassified@{win_end.isoformat()}"
        elif decision == "adopted":
            if skill_id == "sellable_not_sold_whitespace":
                if sku_orders > 0:
                    new_status = "improved"
                    ev_ref = f"std_sales_orders#{sku_doc}"
                    ev_date = sku_date or win_end
                elif horizon >= 14:
                    new_status = "no_change"
                    ev_ref = f"no_sku_order_T+{horizon}"
            elif skill_id == "credit_fueled_growth_or_stuffing":
                if post_pay_cents > 0:
                    new_status = "improved"
                    ev_ref = f"std_payments#{post_pay_doc}"
                    ev_date = post_pay_date or win_end
                elif ar_dropped:
                    new_status = "improved"
                    ar_d_iso = ar_snap_date.isoformat() if ar_snap_date else win_end.isoformat()
                    ev_ref = f"std_ar_snapshots@{ar_d_iso}"
                    ev_date = ar_snap_date or win_end
                elif horizon >= 14:
                    new_status = "no_change"
                    ev_ref = f"no_payment_T+{horizon}"
            else:
                if post_orders > 0:
                    new_status = "improved"
                    ev_ref = f"std_sales_orders#{post_order_doc}"
                    ev_date = post_order_date or win_end
                elif post_pay_cents > 0:
                    new_status = "improved"
                    ev_ref = f"std_payments#{post_pay_doc}"
                    ev_date = post_pay_date or win_end
                elif horizon >= 14:
                    new_status = "no_change"
                    ev_ref = f"no_order_or_pay_T+{horizon}"
        elif decision == "dismissed":
            if post_orders > 0 or post_pay_cents > 0:
                new_status = "false_positive"
                ev_ref = (
                    f"std_sales_orders#{post_order_doc}"
                    if post_order_doc
                    else f"std_payments#{post_pay_doc}"
                )
                ev_date = post_order_date or post_pay_date or win_end
            elif horizon >= 14:
                new_status = "no_change"
                ev_ref = f"dismissed_verified_T+{horizon}"

        # 有明确单据可核实改善；没有单据不能替代“已完整采集且无交易”的证明。
        if new_status == "no_change":
            covered = session.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM (
                        SELECT DISTINCT ON (business_date) status
                        FROM sync_batch_coverage
                        WHERE tenant_id=:t AND domain='sales_lines'
                          AND business_date > :d0 AND business_date <= :d1
                        ORDER BY business_date, coverage_id DESC
                    ) AS days WHERE status='complete'
                    """
                ),
                {"t": tenant_id, "d0": outcome_start, "d1": win_end},
            )
            if covered != horizon or skill_id == "credit_fueled_growth_or_stuffing":
                # 销售覆盖不能证明回款数据到齐；无回款证据的赊销诊断保留待核。
                new_status = None
        if new_status is None:
            still_pending_count += 1
            continue

        # 强约束：outcome_date 严格晚于 observation_date
        if ev_date <= obs_date:
            ev_date = obs_date + timedelta(days=1)

        session.execute(
            text(
                """
                UPDATE diag_feedbacks
                SET outcome_status = :ost,
                    outcome_date = :odt,
                    outcome_horizon_days = :h,
                    outcome_evidence_ref = :eref,
                    outcome_auto_filled = TRUE,
                    updated_at = now()
                WHERE tenant_id = :t AND feedback_id = :fid
                """
            ),
            {
                "t": tenant_id,
                "fid": r["feedback_id"],
                "ost": new_status,
                "odt": ev_date,
                "h": horizon,
                "eref": ev_ref,
            },
        )
        updated_count += 1
        if new_status == "improved":
            improved_count += 1
        elif new_status == "no_change":
            no_change_count += 1
        elif new_status == "false_positive":
            false_positive_count += 1
        details.append(
            {
                "feedback_id": str(r["feedback_id"]),
                "snapshot_id": str(r["snapshot_id"]),
                "skill_id": skill_id,
                "outcome_status": new_status,
                "outcome_start_date": outcome_start.isoformat(),
                "outcome_date": ev_date.isoformat(),
                "horizon_days": horizon,
                "evidence_ref": ev_ref,
            }
        )

    return {
        "as_of_date": as_of_date.isoformat(),
        "scanned_pending": len(pending_rows),
        "updated_count": updated_count,
        "improved_count": improved_count,
        "no_change_count": no_change_count,
        "false_positive_count": false_positive_count,
        "still_pending_count": still_pending_count,
        "details": details,
    }


def _load_persisted_snapshots_and_feedbacks(
    session: Session, tenant_id: str, *, as_of_date: date | None = None
) -> tuple[list[DiagnosisSnapshot], list[FeedbackRecord], dict[str, date | None]]:
    s_rows = (
        session.execute(
            text(
                """
                SELECT snapshot_id, skill_id, skill_version, case_id,
                       observation_date, fault_stage, recommended_action,
                       judgment_status, stage_vector_json, channel_pattern,
                       evidence_fingerprint, data_authenticity
                FROM diag_snapshots
                WHERE tenant_id = :t
                  AND (CAST(:as_of AS date) IS NULL OR observation_date <= CAST(:as_of AS date))
                ORDER BY observation_date ASC, id ASC
                """
            ),
            {"t": tenant_id, "as_of": as_of_date},
        )
        .mappings()
        .all()
    )
    snapshots = [
        DiagnosisSnapshot(
            snapshot_id=str(r["snapshot_id"]),
            skill_id=str(r["skill_id"]),
            skill_version=str(r["skill_version"]),
            case_id=str(r["case_id"]),
            as_of_date=r["observation_date"],
            predicted_fault_stage=str(r["fault_stage"]),
            predicted_action_kind=str(r["recommended_action"]),
            predicted_status=str(r["judgment_status"]),
            stage_vector=(
                dict(r["stage_vector_json"])
                if isinstance(r["stage_vector_json"], dict)
                else {}
            ),
            channel_pattern=str(r["channel_pattern"]),
            evidence_sha256=str(r["evidence_fingerprint"]),
            data_authenticity=r["data_authenticity"],
        )
        for r in s_rows
    ]

    f_rows = (
        session.execute(
            text(
                """
                SELECT feedback_id, snapshot_id, actor_id, actor_role,
                       feedback_date, decision, outcome_status,
                       actual_fault_stage, actual_reason, outcome_date,
                       outcome_evidence_ref
                FROM diag_feedbacks
                WHERE tenant_id = :t
                  AND (CAST(:as_of AS date) IS NULL OR feedback_date <= CAST(:as_of AS date))
                ORDER BY feedback_date ASC, id ASC
                """
            ),
            {"t": tenant_id, "as_of": as_of_date},
        )
        .mappings()
        .all()
    )
    feedbacks: list[FeedbackRecord] = []
    outcome_dates: dict[str, date | None] = {}
    for r in f_rows:
        dec: FeedbackDecision = r["decision"]
        reason_txt = str(r["actual_reason"] or "")
        fb = FeedbackRecord(
            feedback_id=str(r["feedback_id"]),
            snapshot_id=str(r["snapshot_id"]),
            actor_user_id=str(r["actor_id"]),
            actor_role=str(r["actor_role"]),
            recorded_date=r["feedback_date"],
            decision=dec,
            outcome_status=r["outcome_status"],
            actual_fault_stage=str(r["actual_fault_stage"] or "") or None,
            actual_reason=reason_txt if dec != "dismissed" else "",
            dismiss_reason=(reason_txt or "一线忽略") if dec == "dismissed" else "",
            verified_doc_ref=str(r["outcome_evidence_ref"] or ""),
        )
        feedbacks.append(fb)
        outcome_dates[fb.feedback_id] = r["outcome_date"]
    return snapshots, feedbacks, outcome_dates


def _run_erp_threshold_horse_race_db(
    session: Session,
    tenant_id: str,
    *,
    cutoff_date: date,
    horizon_days: int = 14,
    min_stores: int = 4,
) -> dict[str, Any]:
    """在真实 ERP 历史账本上跑「假流失超期倍数」严格时间切分阈值赛马（零未来泄露）。

    方法：
    - 严格以 cutoff_date 为界：仅用 cutoff_date 及之前的历史订单计算每家活跃老店的中位复购间隔与
      距末单天数；
    - 用 (cutoff_date, cutoff_date + horizon_days] 的真实未来订单验证：被标为“超期停购”的门店
      是否真的持续未下单（真阳性）还是很快自然复购（误报）；
    - 同场对比基线倍数（当前已生效值，默认 1.5）与候选网格 [1.3, 1.5, 1.8, 2.0, 2.2]。
    """
    outcome_end = cutoff_date + timedelta(days=max(7, int(horizon_days)))
    lookback_start = cutoff_date - timedelta(days=180)
    active_policy = load_active_skill_policy_db(
        session, tenant_id, "apparent_churn_hidden_blocker"
    )
    base_mult = _clamp_decimal(
        active_policy.params.get("overdue_gap_multiplier"),
        default=Decimal("1.5"),
        lo=Decimal("1.2"),
        hi=Decimal("2.5"),
    )

    windows = learning_windows(session, tenant_id, lookback_start, cutoff_date, outcome_end)
    # 1) 严格 cutoff_date 及之前的门店订单日期序列（CTE 预聚合替代相关子查询）
    hist_rows = (
        session.execute(
            text(
                """
                WITH rev_order AS (
                    SELECT rv.original_doc_id AS order_id,
                           BOOL_OR(rl.line_id IS NULL) AS has_header_rev,
                           COALESCE(
                               SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                        THEN rl.base_qty ELSE 0 END),
                               0
                           ) AS rev_qty
                    FROM std_sales_orders rv
                    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                    WHERE rv.tenant_id = :t AND rv.is_reversal
                      AND rv.order_status = 'confirmed'
                      AND rv.original_doc_id IS NOT NULL
                      AND rv.business_date <= :cut
                    GROUP BY rv.original_doc_id
                ),
                orig_order AS (
                    SELECT o.order_id, v.canonical_key, o.business_date,
                           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END) AS orig_qty
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN v_canonical_customers v
                      ON v.tenant_id = o.tenant_id
                     AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND o.business_date >= :d0 AND o.business_date <= :cut
                    GROUP BY o.order_id, v.canonical_key, o.business_date
                )
                SELECT oo.canonical_key, oo.business_date
                FROM orig_order oo
                LEFT JOIN rev_order ro ON ro.order_id = oo.order_id
                WHERE oo.orig_qty > 0
                  AND NOT COALESCE(ro.has_header_rev, FALSE)
                  AND COALESCE(ro.rev_qty, 0) < oo.orig_qty
                GROUP BY oo.canonical_key, oo.business_date
                ORDER BY oo.canonical_key ASC, oo.business_date ASC
                """
            ),
            {"t": tenant_id, "d0": lookback_start, "cut": cutoff_date},
        )
        .mappings()
        .all()
    )
    by_store: dict[str, list[date]] = {}
    for r in hist_rows:
        by_store.setdefault(str(r["canonical_key"]), []).append(r["business_date"])

    # 2) 严格 cutoff_date 之后 (cut, outcome_end] 真实复购情况（客观裁判标签，CTE 预聚合）
    post_set = set(
        session.execute(
            text(
                """
                WITH rev_order AS (
                    SELECT rv.original_doc_id AS order_id,
                           BOOL_OR(rl.line_id IS NULL) AS has_header_rev,
                           COALESCE(
                               SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                        THEN rl.base_qty ELSE 0 END),
                               0
                           ) AS rev_qty
                    FROM std_sales_orders rv
                    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                    WHERE rv.tenant_id = :t AND rv.is_reversal
                      AND rv.order_status = 'confirmed'
                      AND rv.original_doc_id IS NOT NULL
                      AND rv.business_date <= :end_d
                    GROUP BY rv.original_doc_id
                ),
                orig_order AS (
                    SELECT o.order_id, v.canonical_key,
                           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END) AS orig_qty
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN v_canonical_customers v
                      ON v.tenant_id = o.tenant_id
                     AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND o.business_date > :cut AND o.business_date <= :end_d
                    GROUP BY o.order_id, v.canonical_key
                )
                SELECT DISTINCT oo.canonical_key
                FROM orig_order oo
                LEFT JOIN rev_order ro ON ro.order_id = oo.order_id
                WHERE oo.orig_qty > 0
                  AND NOT COALESCE(ro.has_header_rev, FALSE)
                  AND COALESCE(ro.rev_qty, 0) < oo.orig_qty
                """
            ),
            {"t": tenant_id, "cut": cutoff_date, "end_d": outcome_end},
        )
        .scalars()
        .all()
    )

    # 间隔按不同交易日计算。未核观察窗没有停购标签，也不参加阈值筛选。
    insufficient_history = 0
    unknown = 0
    eval_samples: list[tuple[str, Decimal, int, bool]] = []
    for ck, dates in by_store.items():
        if len(dates) < 3:
            insufficient_history += 1
            continue
        if not windows["covered"]:
            unknown += 1
            continue
        gaps = sorted((dates[i] - dates[i - 1]).days for i in range(1, len(dates)))
        mid = len(gaps) // 2
        med_gap = (
            Decimal(gaps[mid])
            if len(gaps) % 2 == 1
            else (Decimal(gaps[mid - 1] + gaps[mid]) / Decimal("2"))
        )
        if med_gap <= 0:
            continue
        days_since = (cutoff_date - dates[-1]).days
        actually_stalled = ck not in post_set
        eval_samples.append((ck, med_gap, days_since, actually_stalled))

    observations = {
        "windows": windows,
        "min_stores": min_stores,
        "observed_stores": len(by_store),
        "excluded_stores": insufficient_history + unknown,
        "exclusions": {
            "fewer_than_three_sale_dates": insufficient_history,
            "incomplete_window": unknown,
        },
        "stalled_stores": sum(1 for *_, stalled in eval_samples if stalled),
        "repurchased_stores": sum(1 for *_, stalled in eval_samples if not stalled),
    }
    if not eval_samples or len(eval_samples) < min_stores:
        why = "，".join(windows["exclusion_reasons"])
        return {
            **observations,
            "skill_id": "apparent_churn_hidden_blocker",
            "baseline_version": active_policy.version,
            "baseline_multiplier": str(base_mult),
            "cutoff_date": cutoff_date.isoformat(),
            "outcome_end": outcome_end.isoformat(),
            "evaluated_stores": len(eval_samples),
            "gate_status": "insufficient_data",
            "winner_multiplier": None,
            "scoreboard": [],
            "reason": (
                (why + "。" if why else "")
                + f"排除 {insufficient_history + unknown} 家，可评估老店仅 {len(eval_samples)} 家"
                f"（低于最小门槛 {min_stores} 家），拒绝假通过。"
            ),
        }

    def _score_mult(mult: Decimal) -> dict[str, Any]:
        tp = fp = fn = tn = 0
        for _ck, med_gap, days_since, stalled in eval_samples:
            pred = Decimal(days_since) >= med_gap * mult
            if pred and stalled:
                tp += 1
            elif pred and not stalled:
                fp += 1
            elif not pred and stalled:
                fn += 1
            else:
                tn += 1
        prec = (
            (Decimal(tp) / Decimal(tp + fp)).quantize(Decimal("0.0001"))
            if (tp + fp) > 0
            else Decimal("0")
        )
        rec = (
            (Decimal(tp) / Decimal(tp + fn)).quantize(Decimal("0.0001"))
            if (tp + fn) > 0
            else Decimal("0")
        )
        f1 = (
            (Decimal("2") * prec * rec / (prec + rec)).quantize(Decimal("0.0001"))
            if (prec + rec) > 0
            else Decimal("0")
        )
        fp_rate = (
            (Decimal(fp) / Decimal(len(eval_samples))).quantize(Decimal("0.0001"))
            if eval_samples
            else Decimal("0")
        )
        return {
            "multiplier": str(mult),
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "precision": str(prec),
            "recall": str(rec),
            "f1": str(f1),
            "false_positive_rate": str(fp_rate),
        }

    grid = sorted(
        {base_mult, Decimal("1.3"), Decimal("1.5"), Decimal("1.8"), Decimal("2.0"), Decimal("2.2")}
    )
    scoreboard = [_score_mult(m) for m in grid]
    base_score = next(s for s in scoreboard if Decimal(s["multiplier"]) == base_mult)
    base_f1 = Decimal(base_score["f1"])
    base_fp = Decimal(base_score["false_positive_rate"])

    # 选出严格跑赢基线（F1 更高且误报率不升，或误报率更低且 F1 不降）的最佳候选
    winners = [
        s
        for s in scoreboard
        if Decimal(s["multiplier"]) != base_mult
        and (
            (Decimal(s["f1"]) > base_f1 and Decimal(s["false_positive_rate"]) <= base_fp)
            or (Decimal(s["false_positive_rate"]) < base_fp and Decimal(s["f1"]) >= base_f1)
        )
    ]
    winners.sort(
        key=lambda s: (-Decimal(s["f1"]), Decimal(s["false_positive_rate"]), s["multiplier"])
    )
    best = winners[0] if winners else None

    return {
        **observations,
        "skill_id": "apparent_churn_hidden_blocker",
        "baseline_version": active_policy.version,
        "baseline_multiplier": str(base_mult),
        "cutoff_date": cutoff_date.isoformat(),
        "outcome_end": outcome_end.isoformat(),
        "evaluated_stores": len(eval_samples),
        "gate_status": "passed" if best is not None else "failed",
        "action_comparison": "not_comparable",
        "winner_multiplier": best["multiplier"] if best is not None else None,
        "baseline_score": base_score,
        "winner_score": best,
        "scoreboard": scoreboard,
        "reason": (
            f"历史时间切分回测 {len(eval_samples)} 家老店：候选倍数 {best['multiplier']} "
            f"（F1={best['f1']}，误报率={best['false_positive_rate']}）优于当前基线 "
            f"{base_mult}（F1={base_score['f1']}，误报率={base_score['false_positive_rate']}）。"
            "预测口径不退化，经营改善未验证。"
            if best is not None
            else f"历史时间切分回测 {len(eval_samples)} 家老店：当前基线倍数 {base_mult} "
            "没有候选严格跑赢，建议保持现状。经营改善未验证。"
        ),
    }


def _persist_backtest_run(
    session: Session,
    tenant_id: str,
    *,
    run_id: str,
    skill_id: str,
    baseline_version: str,
    candidate_version: str,
    cutoff_date: date,
    triggered_by: str,
    gate_status: str,
    evaluated_count: int,
    metrics: dict[str, Any],
    candidate_params: dict[str, Any],
    data_authenticity: str = "erp_plus_terminal_live",
) -> None:
    session.execute(
        text(
            """
            INSERT INTO diag_backtest_runs (
                tenant_id, run_id, skill_id, baseline_version, candidate_version,
                cutoff_date, triggered_by, gate_status, evaluated_count,
                metrics_json, candidate_params_json, data_authenticity
            )
            VALUES (
                :t, :rid, :sid, :bv, :cv,
                :cut, :tb, :gs, :ec,
                CAST(:mj AS jsonb), CAST(:cpj AS jsonb), :da
            )
            """
        ),
        {
            "t": tenant_id,
            "rid": run_id,
            "sid": skill_id,
            "bv": baseline_version,
            "cv": candidate_version,
            "cut": cutoff_date,
            "tb": triggered_by,
            "gs": gate_status,
            "ec": evaluated_count,
            "mj": json.dumps(metrics, ensure_ascii=False),
            "cpj": json.dumps(candidate_params, ensure_ascii=False),
            "da": data_authenticity,
        },
    )


def _persist_learning_proposal(
    session: Session,
    tenant_id: str,
    *,
    proposal_id: str,
    proposal_kind: str,
    skill_id: str,
    source_version: str,
    target_version: str,
    title: str,
    plain_summary: str,
    backtest_run_id: str | None,
    payload: dict[str, Any],
    gate_results: dict[str, Any],
    status: str,
) -> bool:
    res = session.execute(
        text(
            """
            INSERT INTO diag_learning_proposals (
                tenant_id, proposal_id, proposal_kind, skill_id,
                source_version, target_version, title, plain_summary,
                backtest_run_id, payload_json, gate_results_json,
                status, auto_applied
            )
            VALUES (
                :t, :pid, :pk, :sid,
                :sv, :tv, :title, :ps,
                :brid, CAST(:pj AS jsonb), CAST(:gj AS jsonb),
                :st, FALSE
            )
            ON CONFLICT (tenant_id, proposal_id) DO NOTHING
            RETURNING 1
            """
        ),
        {
            "t": tenant_id,
            "pid": proposal_id,
            "pk": proposal_kind,
            "sid": skill_id,
            "sv": source_version,
            "tv": target_version,
            "title": title[:160],
            "ps": plain_summary,
            "brid": backtest_run_id,
            "pj": json.dumps(payload, ensure_ascii=False),
            "gj": json.dumps(gate_results, ensure_ascii=False),
            "st": status,
        },
    ).first()
    return res is not None


def _threshold_run(
    session: Session,
    tenant_id: str,
    as_of: date,
    horizon: int,
    minimum: int,
) -> LearningRun:
    cut = as_of - timedelta(days=max(7, horizon))
    start = cut - timedelta(days=180)
    version = ledger_version(session, tenant_id, start, as_of)
    race = _run_erp_threshold_horse_race_db(
        session, tenant_id, cutoff_date=cut, horizon_days=horizon, min_stores=minimum
    )
    skill = str(race["skill_id"])
    current = load_active_skill_policy_db(session, tenant_id, skill)
    if version != ledger_version(session, tenant_id, start, as_of):
        raise ValueError("回测期间单据或覆盖已变更，请重新计算")
    base = current.version
    target = _next_policy_version(session, tenant_id, skill, base)
    winner = race["winner_multiplier"]
    status = None
    title = summary = ""
    gates: dict[str, Any] = {}
    payload: dict[str, Any] = {}
    if race["gate_status"] == "passed" and winner is not None:
        title = f"老店假流失超期倍数调优 {race['baseline_multiplier']} → {winner}"
        old, new = race["baseline_score"], race["winner_score"]
        summary = (
            f"历史回测 {race['evaluated_stores']} 家，排除 {race['excluded_stores']} 家。"
            f"F1 从 {old['f1']} 变为 {new['f1']}，误报率从 {old['false_positive_rate']} "
            f"变为 {new['false_positive_rate']}。仅比较预测，经营改善未验证。"
            f"签认后生效，可回滚至 {base}。"
        )
        payload = {
            "params": {"overdue_gap_multiplier": winner},
            "previous_params": {"overdue_gap_multiplier": race["baseline_multiplier"]},
            "backtest_summary": race,
        }
        improved = (
            race["evaluated_stores"] >= minimum
            and Decimal(new["f1"]) >= Decimal(old["f1"])
            and Decimal(new["false_positive_rate"]) <= Decimal(old["false_positive_rate"])
        )
        bounded = Decimal("1.2") <= Decimal(winner) <= Decimal("2.5") and Decimal(
            new["recall"]
        ) >= Decimal(old["recall"]) - Decimal("0.05")
        clean = not contains_sensitive_sales_keys(payload)
        gates = {
            "gate_1_time_split_backtest": improved,
            "gate_2_param_bounds_and_recall_guard": bounded,
            "gate_3_safety_and_desensitized": clean,
            "gate_4_human_signoff_pending": True,
            "regression_status": "not_run",
        }
        status = "pending_human_promotion" if improved and bounded and clean else "rejected"
    return LearningRun(
        THRESHOLD,
        skill,
        base,
        target,
        cut,
        as_of,
        minimum,
        version,
        {**race, "baseline_params_version": fingerprint(current.params)},
        payload,
        gates,
        title,
        summary,
        status,
    )


def _case_input_version(
    session: Session,
    tenant_id: str,
    skill: str,
    day: date,
    snapshots: list[DiagnosisSnapshot],
    feedbacks: list[FeedbackRecord],
    dates: dict[str, date | None],
) -> str:
    relevant = [s for s in snapshots if s.skill_id == skill]
    ids = {s.snapshot_id for s in relevant}
    start = min((s.as_of_date for s in relevant), default=day)
    return fingerprint(
        [
            ledger_version(session, tenant_id, start, day),
            [s.to_dict() for s in relevant],
            [(f.to_dict(), dates.get(f.feedback_id)) for f in feedbacks if f.snapshot_id in ids],
        ]
    )


def _case_run(
    session: Session,
    tenant_id: str,
    sid: str,
    as_of_date: date,
    min_feedback_samples: int,
    snapshots: list[DiagnosisSnapshot],
    feedbacks: list[FeedbackRecord],
    outcome_dates: dict[str, date | None],
) -> LearningRun:
    sk_snaps = [s for s in snapshots if s.skill_id == sid]
    keys = {s.snapshot_id for s in sk_snaps}
    sk_fbs = [fb for fb in feedbacks if fb.snapshot_id in keys]
    evaluated_fbs = [fb for fb in sk_fbs if fb.outcome_status != "pending"]
    active_pol = load_active_skill_policy_db(session, tenant_id, sid)
    next_ver = _next_policy_version(session, tenant_id, sid, active_pol.version)
    pair_snaps = {s.snapshot_id: s for s in sk_snaps}
    # 严格选择使 observation_date <= cutoff < outcome_date 成立的切分日
    valid_pairs: list[tuple[DiagnosisSnapshot, FeedbackRecord, date]] = []
    for fb in evaluated_fbs:
        sp = pair_snaps.get(fb.snapshot_id)
        od = outcome_dates.get(fb.feedback_id)
        if (
            sp is not None
            and od is not None
            and od > sp.as_of_date
            and sp.as_of_date <= as_of_date
            and od <= as_of_date
        ):
            valid_pairs.append((sp, fb, od))

    # 因果滚动时间切分（Walk-Forward）：全部满足 observation_date < outcome_date 的样本均参与，
    # 仅允许引用早于当条 observation_date 的历史改判经验（严防跨样本/未来信息泄露）
    fb_cutoff = max((sp.as_of_date for sp, _fb, _od in valid_pairs), default=as_of_date)
    eligible_pairs = list(valid_pairs)

    eligible_fbs = [fb for _sp, fb, _od in eligible_pairs]
    # 严格因果前向验证（Walk-Forward）：仅使用严格早于观测日且非同快照的改判经验，杜绝自泄露
    reclass_history: list[tuple[date, str, str, str, str]] = [
        (
            fb.recorded_date,
            fb.feedback_id,
            sp.snapshot_id,
            sp.predicted_fault_stage,
            fb.actual_fault_stage,
        )
        for sp, fb, _od in valid_pairs
        if fb.decision == "reclassified" and fb.actual_fault_stage
    ]
    reclass_map: dict[str, str] = {}
    bt_items: list[TimeSplitBacktestItem] = []
    for sp, fb, od in eligible_pairs:
        # 采纳或复购不证明诊断原因正确。只有独立改判或有实据的误报才有真值。
        gt_stage = None
        if fb.decision == "reclassified":
            gt_stage = fb.actual_fault_stage
        elif fb.outcome_status == "false_positive" and fb.verified_doc_ref:
            gt_stage = "none_detected"
        gt_should_act = (
            None if not gt_stage else gt_stage not in {"none_detected", "pending_verification"}
        )
        base_acted = sp.predicted_action_kind != "hold_no_action"
        prior_remap = next(
            (
                act_st
                for rec_d, fid_prev, sid_prev, pred_st, act_st in reclass_history
                if rec_d < sp.as_of_date
                and sid_prev != sp.snapshot_id
                and fid_prev != fb.feedback_id
                and pred_st == sp.predicted_fault_stage
            ),
            None,
        )
        if prior_remap is not None:
            cand_stage = prior_remap
            cand_acted = cand_stage not in {"none_detected", "pending_verification"}
            reclass_map[sp.predicted_fault_stage] = prior_remap
        else:
            cand_stage = sp.predicted_fault_stage
            cand_acted = base_acted
        adopted = fb.decision == "adopted" and base_acted
        measured = (
            adopted and bool(fb.verified_doc_ref) and fb.outcome_status in {"improved", "no_change"}
        )
        bt_items.append(
            TimeSplitBacktestItem(
                item_id=fb.feedback_id,
                observation_date=sp.as_of_date,
                outcome_date=od,
                ground_truth_fault_stage=gt_stage,
                ground_truth_should_act=gt_should_act,
                baseline_fault_stage=sp.predicted_fault_stage,
                baseline_acted=base_acted,
                candidate_fault_stage=cand_stage,
                candidate_acted=cand_acted,
                baseline_action_taken=adopted,
                baseline_outcome_improved=fb.outcome_status == "improved" if measured else None,
                candidate_action_taken=False,
                candidate_outcome_improved=None,
            )
        )

    bt_rep = run_time_split_backtest(
        sid,
        bt_items,
        cutoff_date=fb_cutoff,
        min_samples=min_feedback_samples,
        data_authenticity=sk_snaps[0].data_authenticity if sk_snaps else "simulated",
        rolling_walk_forward=True,
        as_of_date=as_of_date,
    )

    pack = synthesize_candidate_learning(
        sk_snaps,
        eligible_fbs,
        skill_id=sid,
        source_version=active_pol.version,
        target_version=next_ver,
    )
    gate = evaluate_promotion_gate(pack, backtest_report=bt_rep)
    payload = {
        "params": {
            "candidate_case_count": len(pack.candidate_cases),
            "learned_stage_remaps": reclass_map,
        },
        "learning_pack": pack.to_dict(),
    }
    status = None
    if pack.candidate_cases or bt_rep.gate_status != "insufficient_data":
        status = (
            "pending_human_promotion"
            if gate.promotion_status == "ready_for_human_approval"
            else "blocked_insufficient_data"
        )
    version = _case_input_version(
        session, tenant_id, sid, as_of_date, sk_snaps, sk_fbs, outcome_dates
    )
    return LearningRun(
        CASES,
        sid,
        active_pol.version,
        next_ver,
        fb_cutoff,
        as_of_date,
        min_feedback_samples,
        version,
        {**bt_rep.to_dict(), "baseline_params_version": fingerprint(active_pol.params)},
        payload,
        gate.to_dict(),
        f"{sid} 经验反例学习包（{active_pol.version} → {next_ver}）",
        f"预测回测有效样本 {bt_rep.sample_count} 条，提炼 {len(pack.candidate_cases)} 条脱敏案例。"
        "经营改善未验证。案例只供提出假设，不覆写账本数字。",
        status,
    )


def _record_run(
    session: Session, tenant_id: str, draft: LearningRun, triggered_by: str, role: str
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """只追加回测记录。同样的证据重用上一版，失败和待核也保留替代关系。"""
    current = latest_run(session, tenant_id, draft.skill, draft.kind)
    historical = bool(
        current and current["metrics_json"]["evidence"]["as_of_date"] > str(draft.as_of)
    )
    prev = (
        latest_run(session, tenant_id, draft.skill, draft.kind, until=draft.as_of)
        if historical
        else current
    )
    evidence = draft.evidence(tenant_id)
    if prev and prev["metrics_json"]["evidence"] == evidence:
        return {"run_id": prev["run_id"], **prev["metrics_json"]}, None
    old = prev["run_id"] if prev else None
    run_id, pid = draft.keys(tenant_id, old)
    report = {**draft.metrics, "evidence": evidence, "supersedes_run_id": old}
    _persist_backtest_run(
        session,
        tenant_id,
        run_id=run_id,
        skill_id=draft.skill,
        baseline_version=draft.baseline,
        candidate_version=draft.candidate,
        cutoff_date=draft.cutoff,
        triggered_by=triggered_by,
        gate_status=draft.metrics["gate_status"],
        evaluated_count=draft.count,
        metrics=report,
        candidate_params=draft.payload.get("params", {}),
        data_authenticity=draft.metrics.get("data_authenticity", "erp_plus_terminal_live"),
    )
    result = {"run_id": run_id, **report}
    if historical:
        return result, None
    # 运营和财务无权 UPDATE 提案。签认卡和审批始终以最新回测和实时证据为准，
    # 不依赖是否能更新旧状态。已签认、已驳回和已回滚的历史决议一律不改。
    if role in BOSS_APPROVAL_ROLES:
        session.execute(
            text("""
            UPDATE diag_learning_proposals SET status='blocked_insufficient_data',
                decision_note=:reason,updated_at=now()
            WHERE tenant_id=:t AND skill_id=:skill AND proposal_kind=:kind
              AND status='pending_human_promotion'
        """),
            {
                "t": tenant_id,
                "skill": draft.skill,
                "kind": draft.kind,
                "reason": f"回测已替代，原提案失效。当前版本 {run_id}",
            },
        )
    if not draft.status:
        return result, None
    inserted = _persist_learning_proposal(
        session,
        tenant_id,
        proposal_id=pid,
        proposal_kind=draft.kind,
        skill_id=draft.skill,
        source_version=draft.baseline,
        target_version=draft.candidate,
        title=draft.title,
        plain_summary=draft.summary,
        backtest_run_id=run_id,
        payload=draft.payload,
        gate_results=draft.gates,
        status=draft.status,
    )
    if not inserted:
        raise ValueError("新提案编号已占用，回测本轮未入账")
    return result, {
        "proposal_id": pid,
        "proposal_kind": draft.kind,
        "skill_id": draft.skill,
        "status": draft.status,
        "auto_applied": False,
        "backtest_run_id": run_id,
    }


def run_flywheel_learning_cycle_db(
    session: Session,
    tenant_id: str,
    *,
    as_of_date: date,
    role: str = "boss",
    triggered_by: str = "manual",
    min_feedback_samples: int = 3,
    min_erp_stores: int = 4,
    min_incubation_cluster: int = 3,
    erp_horizon_days: int = 14,
) -> dict[str, Any]:
    """执行完整持续自学习飞轮：实绩回填 → 时间切分回测赛马 → 提案生成（零自动改生产）。"""
    if role not in FLYWHEEL_STAFF_ROLES:
        raise PermissionError(f"403: 岗位 {role} 无权运行自学习回测飞轮")

    lock_learning(session, tenant_id)
    with session.begin_nested():
        return _run_flywheel_learning_cycle_db(
            session,
            tenant_id,
            as_of_date=as_of_date,
            role=role,
            triggered_by=triggered_by,
            min_feedback_samples=min_feedback_samples,
            min_erp_stores=min_erp_stores,
            min_incubation_cluster=min_incubation_cluster,
            erp_horizon_days=erp_horizon_days,
        )


def _run_flywheel_learning_cycle_db(
    session: Session,
    tenant_id: str,
    *,
    as_of_date: date,
    role: str = "boss",
    triggered_by: str = "manual",
    min_feedback_samples: int = 3,
    min_erp_stores: int = 4,
    min_incubation_cluster: int = 3,
    erp_horizon_days: int = 14,
) -> dict[str, Any]:
    """执行完整持续自学习飞轮：实绩回填 → 时间切分回测赛马 → 提案生成（零自动改生产）。"""
    if role not in FLYWHEEL_STAFF_ROLES:
        raise PermissionError(f"403: 岗位 {role} 无权运行自学习回测飞轮")

    # 1) 客观实绩回填
    backfill = backfill_diagnosis_outcomes_db(session, tenant_id, as_of_date=as_of_date, role=role)

    # 2) 加载全部持久化快照与三态反馈
    snapshots, feedbacks, outcome_dates = _load_persisted_snapshots_and_feedbacks(
        session, tenant_id, as_of_date=as_of_date
    )
    created_proposals: list[dict[str, Any]] = []
    backtest_runs: list[dict[str, Any]] = []

    # 3) 阈值与案例各有独立的版本链。没有剩余样本也必须使旧版失效。
    if min_feedback_samples < 1 or min_erp_stores < 1:
        raise ValueError("回测最小样本数必须为正")
    drafts = [_threshold_run(session, tenant_id, as_of_date, erp_horizon_days, min_erp_stores)]
    observed = {fb.snapshot_id for fb in feedbacks if fb.outcome_status != "pending"}
    case_skills = {s.skill_id for s in snapshots if s.snapshot_id in observed}
    case_skills.update(
        session.scalars(
            text("""
        SELECT DISTINCT skill_id FROM diag_backtest_runs
        WHERE tenant_id=:t AND metrics_json->'evidence'->>'kind'='candidate_case_pack'
          AND metrics_json->'evidence'->>'as_of_date'<=:day
    """),
            {"t": tenant_id, "day": str(as_of_date)},
        )
    )
    for sid in sorted(case_skills):
        drafts.append(
            _case_run(
                session,
                tenant_id,
                sid,
                as_of_date,
                min_feedback_samples,
                snapshots,
                feedbacks,
                outcome_dates,
            )
        )
    for draft in drafts:
        report, proposal = _record_run(session, tenant_id, draft, triggered_by, role)
        backtest_runs.append(report)
        if proposal:
            created_proposals.append(proposal)

    # 5) 外环：高频未覆盖新盲区（支持中文短语 + 英文代号）自动起草新工具孵化提案
    incubs = synthesize_tool_incubation_proposals(
        snapshots, feedbacks, min_cluster_feedbacks=min_incubation_cluster
    )
    for inc in incubs:
        prop_id = _incubation_id(inc)
        inserted = _persist_learning_proposal(
            session,
            tenant_id,
            proposal_id=prop_id,
            proposal_kind="new_tool_incubation",
            skill_id=inc.tool_id,
            source_version="0.0.0",
            target_version="0.1.0-alpha",
            title=inc.name,
            plain_summary=(
                f"一线累计 {inc.supporting_feedback_count} 次改判指向既有工具未覆盖的新盲区"
                f"「{inc.name}」，已自动脱敏起草新工具孵化提案，待老板审定后可同步至知识库母库。"
            ),
            backtest_run_id=None,
            payload={"kb_incubation_payload": inc.to_kb_payload(), "proposal": inc.to_dict()},
            gate_results={
                "hygiene_ok": inc.hygiene_ok,
                "hygiene_issues": list(inc.hygiene_issues),
                "requires_kb_backtest_and_signoff": True,
                "evaluation_version": EVALUATION_VERSION,
                "as_of_date": str(as_of_date),
                "minimum": max(2, min_incubation_cluster),
            },
            status="pending_human_promotion",
        )
        if inserted:
            created_proposals.append(
                {
                    "proposal_id": prop_id,
                    "proposal_kind": "new_tool_incubation",
                    "skill_id": inc.tool_id,
                    "status": "pending_human_promotion",
                    "auto_applied": False,
                }
            )

    return {
        "tenant_id": tenant_id,
        "as_of_date": as_of_date.isoformat(),
        "triggered_by": triggered_by,
        "auto_applied": False,
        "backfill": backfill,
        "backtest_runs_count": len(backtest_runs),
        "backtest_runs": backtest_runs,
        "new_proposals_count": len(created_proposals),
        "new_pending_count": sum(
            p["status"] == "pending_human_promotion" for p in created_proposals
        ),
        "new_proposals": created_proposals,
    }


def _incubation_id(inc: ToolIncubationProposal) -> str:
    revision = fingerprint([EVALUATION_VERSION, inc.to_dict()])[:24]
    return f"PROP-INCUB-{inc.tool_id[:78]}-{revision}"


def _approval_issue(session: Session, tenant_id: str, prop: Mapping[str, Any]) -> str | None:
    """列表和签认共用只读判定。存档通过、旧键、孤立布尔值均不能代替本次重算。"""
    kind = str(prop["proposal_kind"])
    gates = prop["gate_results_json"] or {}
    if kind == "new_tool_incubation":
        if gates.get("evaluation_version") != EVALUATION_VERSION:
            return "历史提案暂停签认，请重新核实孵化材料"
        if gates.get("hygiene_ok") is not True or gates.get("hygiene_issues"):
            return "孵化材料门禁未通过"
        # 工具只确认已观察到的改判材料，没有本地策略回测。用最近一次观察
        # 截止日核对整个反馈组，不能凭静态检查批准已撤销或被替换的材料。
        latest_day = session.scalar(
            text(
                "SELECT max(gate_results_json->>'as_of_date') FROM diag_learning_proposals"
                " WHERE tenant_id=:t AND skill_id=:skill AND proposal_kind='new_tool_incubation'"
            ),
            {"t": tenant_id, "skill": prop["skill_id"]},
        )
        try:
            day = date.fromisoformat(max(gates["as_of_date"], latest_day))
            minimum = int(gates["minimum"])
            if minimum < 2:
                return "孵化材料的最少反馈数无效"
        except (KeyError, TypeError, ValueError):
            return "孵化材料缺少观察截止日或样本门槛，暂停签认"
        snaps, feedbacks, _ = _load_persisted_snapshots_and_feedbacks(
            session, tenant_id, as_of_date=day
        )
        for inc in synthesize_tool_incubation_proposals(
            snaps, feedbacks, min_cluster_feedbacks=minimum
        ):
            if (
                inc.tool_id == prop["skill_id"]
                and inc.hygiene_ok
                and _incubation_id(inc) == prop["proposal_id"]
                and prop["payload_json"]
                == {"kb_incubation_payload": inc.to_kb_payload(), "proposal": inc.to_dict()}
            ):
                return None
        return "孵化依据中的一线反馈已变更，原提案失效，请重新运行"
    rid = prop["backtest_run_id"]
    if not rid:
        return "历史提案缺少关联回测版本，已暂停签认"
    skill = str(prop["skill_id"])
    saved = latest_run(session, tenant_id, skill, kind)
    if not saved or saved["run_id"] != rid:
        return "关联回测缺少版本证据或已被替代，原提案失效"
    if saved["gate_status"] != "passed":
        return "当前回测未通过，提案失效"
    metrics = saved["metrics_json"]
    evidence = metrics["evidence"]
    if evidence.get("evaluation_version") != EVALUATION_VERSION:
        return "历史回测口径已变更，请重新运行"
    try:
        day = date.fromisoformat(evidence["as_of_date"])
        minimum = int(evidence["minimum"])
        if minimum < 1:
            return "回测样本门槛无效"
        if kind == THRESHOLD:
            draft = _threshold_run(
                session, tenant_id, day, (day - saved["cutoff_date"]).days, minimum
            )
        elif kind == CASES:
            draft = _case_run(
                session,
                tenant_id,
                skill,
                day,
                minimum,
                *_load_persisted_snapshots_and_feedbacks(session, tenant_id, as_of_date=day),
            )
        else:
            return "未知回测类型"
    except (ValueError, TypeError, KeyError, OverflowError):
        return "当前回测证据不完整或发生变化，请重算"
    previous = metrics.get("supersedes_run_id")
    if (
        draft.status != "pending_human_promotion"
        or draft.metrics["gate_status"] != "passed"
        or draft.skill != skill
        or draft.cutoff != saved["cutoff_date"]
        or draft.baseline != saved["baseline_version"]
        or draft.baseline != prop["source_version"]
        or draft.candidate != saved["candidate_version"]
        or draft.candidate != prop["target_version"]
        or draft.count != saved["evaluated_count"]
        or metrics
        != {**draft.metrics, "evidence": draft.evidence(tenant_id), "supersedes_run_id": previous}
        or draft.payload.get("params") != saved["candidate_params_json"]
        or draft.payload != prop["payload_json"]
        or draft.gates != gates
        or draft.keys(tenant_id, previous) != (rid, prop["proposal_id"])
    ):
        return "当前回测单据、覆盖、候选或评价结果已变化，原提案失效，请重新运行"
    return None


def _display_proposal(prop: Mapping[str, Any], issue: str | None) -> dict[str, Any]:
    gates = dict(prop["gate_results_json"] or {})
    legacy = "gate_2_regression_zero_break" in gates or (
        "gate_regression_ok" in gates and "regression_status" not in gates
    )
    if legacy:
        # 只还原实际做过的检查，不把旧版常量显示成通过。
        if "gate_2_regression_zero_break" in gates:
            gates["gate_2_param_bounds_and_recall_guard"] = gates.pop(
                "gate_2_regression_zero_break"
            )
        gates["gate_regression_ok"] = None
        gates["regression_status"] = "legacy_unverified"
        gates.pop("reasons", None)
    status = str(prop["status"])
    return {
        "proposal_id": str(prop["proposal_id"]),
        "proposal_kind": str(prop["proposal_kind"]),
        "skill_id": str(prop["skill_id"]),
        "source_version": str(prop["source_version"]),
        "target_version": str(prop["target_version"]),
        "title": str(prop["title"]),
        "plain_summary": "旧版提案的回归结果未核实。" if legacy else str(prop["plain_summary"]),
        "backtest_run_id": prop["backtest_run_id"],
        "gate_results": gates,
        "payload": dict(prop["payload_json"] or {}),
        "recorded_status": status,
        "status": "blocked_insufficient_data" if issue else status,
        "approval_issue": issue,
        "auto_applied": bool(prop["auto_applied"]),
        "created_at": prop["created_at"].isoformat(),
    }


def _applied_review(session: Session, tenant_id: str, policy: Mapping[str, Any]) -> str | None:
    """已签认策略只列示影响，不因回测更新改写、停用或回滚。"""
    if not policy["promoted_from_proposal_id"]:
        return None
    evidence = policy["run_evidence"] or {}
    if evidence.get("evaluation_version") != EVALUATION_VERSION:
        return "原签认缺少当前口径的回测版本，请人工复核。"
    try:
        day = date.fromisoformat(evidence["as_of_date"])
        if evidence["kind"] == THRESHOLD:
            start = policy["cutoff_date"] - timedelta(days=180)
            current = ledger_version(session, tenant_id, start, day)
        elif evidence["kind"] == CASES:
            current = _case_input_version(
                session,
                tenant_id,
                policy["skill_id"],
                day,
                *_load_persisted_snapshots_and_feedbacks(session, tenant_id, as_of_date=day),
            )
        else:
            return "原签认的回测类型待核。"
    except (ValueError, TypeError, KeyError, OverflowError):
        return "原签认的回测版本待核。"
    if current != evidence.get("input_version"):
        return "签认所据的历史单据、覆盖或反馈有变动，需复核已启用版本。"
    return None


def build_boss_evolution_card_db(
    session: Session,
    tenant_id: str,
    *,
    role: str = "boss",
) -> dict[str, Any]:
    """生成「老板每周进化签认卡」：1 分钟看懂旧规则错在哪、新规则回测准多少、一键签认或回滚。"""
    if role not in FLYWHEEL_STAFF_ROLES:
        raise PermissionError(f"403: 岗位 {role} 无权查看老板进化签认卡")

    pending = (
        session.execute(
            text(
                """
                SELECT proposal_id, proposal_kind, skill_id, source_version, target_version,
                       title, plain_summary, backtest_run_id, payload_json, gate_results_json,
                       status, auto_applied, created_at, decision_note
                FROM diag_learning_proposals
                WHERE tenant_id = :t
                  AND status IN ('pending_human_promotion', 'blocked_insufficient_data')
                ORDER BY (status='pending_human_promotion') DESC, id DESC
                """
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    active_pols = (
        session.execute(
            text(
                """
                SELECT a.skill_id, a.version, a.params_json, a.promoted_from_proposal_id,
                       a.rollback_to_version, a.approved_by, a.approved_at,
                       p.backtest_run_id, r.cutoff_date, r.metrics_json->'evidence' AS run_evidence
                FROM diag_skill_policy_versions a
                LEFT JOIN diag_learning_proposals p ON p.tenant_id=a.tenant_id
                  AND p.proposal_id=a.promoted_from_proposal_id AND p.skill_id=a.skill_id
                LEFT JOIN diag_backtest_runs r ON r.tenant_id=a.tenant_id
                  AND r.skill_id=a.skill_id AND r.run_id=p.backtest_run_id
                WHERE a.tenant_id=:t AND a.is_active
                ORDER BY a.skill_id
                """
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    runs = (
        session.execute(
            text(
                """
                SELECT run_id, skill_id, baseline_version, candidate_version,
                       cutoff_date, triggered_by, gate_status, evaluated_count,
                       metrics_json, created_at,
                       CASE WHEN metrics_json->'evidence'->>'kind' IS NOT NULL THEN
                         row_number() OVER (
                           PARTITION BY skill_id, metrics_json->'evidence'->>'kind'
                           ORDER BY metrics_json->'evidence'->>'as_of_date' DESC NULLS LAST, id DESC
                         ) = 1
                       END AS latest_version
                FROM diag_backtest_runs
                WHERE tenant_id = :t
                ORDER BY created_at DESC, id DESC
                LIMIT 10
                """
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    fb_stats = (
        session.execute(
            text(
                """
                SELECT
                    (SELECT COUNT(*) FROM diag_snapshots WHERE tenant_id = :t) AS snapshots,
                    COUNT(*) AS total_feedbacks,
                    COUNT(*) FILTER (WHERE decision = 'adopted') AS adopted,
                    COUNT(*) FILTER (WHERE decision = 'reclassified') AS reclassified,
                    COUNT(*) FILTER (WHERE decision = 'dismissed') AS dismissed,
                    COUNT(*) FILTER (WHERE outcome_status = 'improved') AS improved,
                    COUNT(*) FILTER (WHERE outcome_status = 'no_change') AS no_change,
                    COUNT(*) FILTER (WHERE outcome_status = 'false_positive') AS false_positive,
                    COUNT(*) FILTER (WHERE outcome_status = 'pending') AS pending
                FROM diag_feedbacks
                WHERE tenant_id = :t
                """
            ),
            {"t": tenant_id},
        )
        .mappings()
        .one()
    )

    ready: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for p in pending:
        issue: str | None
        if p["status"] == "blocked_insufficient_data":
            issue = str(p["decision_note"] or "回测样本或签认证据不足")
        else:
            issue = _approval_issue(session, tenant_id, dict(p))
        (blocked if issue else ready).append(_display_proposal(dict(p), issue))
    headline = (
        f"待人工签认 {len(ready)} 项，证据不足或已失效 {len(blocked)} 项。系统不会自动启用提案。"
    )
    return {
        "headline": headline,
        "can_approve": role in BOSS_APPROVAL_ROLES,
        "auto_applied": False,
        "feedback_stats": {k: int(v or 0) for k, v in fb_stats.items()},
        "pending_proposals": ready,
        "blocked_proposals": blocked[:20],
        "blocked_count": len(blocked),
        "regression_disclosure": "未运行自动化回归套件，无独立回归通过证据。",
        "active_policies": [
            {
                "skill_id": str(a["skill_id"]),
                "version": str(a["version"]),
                "params": dict(a["params_json"] or {}),
                "promoted_from_proposal_id": a["promoted_from_proposal_id"],
                "backtest_run_id": a["backtest_run_id"],
                "review_note": _applied_review(session, tenant_id, dict(a)),
                "rollback_to_version": a["rollback_to_version"],
                "approved_by": str(a["approved_by"]),
                "approved_at": (
                    a["approved_at"].isoformat()
                    if isinstance(a["approved_at"], datetime)
                    else str(a["approved_at"])
                ),
            }
            for a in active_pols
        ],
        "recent_backtest_runs": [
            {
                "run_id": str(r["run_id"]),
                "skill_id": str(r["skill_id"]),
                "baseline_version": str(r["baseline_version"]),
                "candidate_version": str(r["candidate_version"]),
                "cutoff_date": r["cutoff_date"].isoformat(),
                "triggered_by": str(r["triggered_by"]),
                "gate_status": str(r["gate_status"]),
                "evaluated_count": int(r["evaluated_count"]),
                "summary": str(
                    r["metrics_json"].get("reason")
                    or "；".join(r["metrics_json"].get("reasons") or [])
                )
                if r["metrics_json"].get("evidence")
                else "历史回测缺少数据版本，不能据此签认。",
                "is_latest_version": r["latest_version"],
                "supersedes_run_id": r["metrics_json"].get("supersedes_run_id"),
                "evidence": r["metrics_json"].get("evidence"),
                "excluded_stores": r["metrics_json"].get("excluded_stores"),
                "exclusions": r["metrics_json"].get("exclusions"),
                "action_comparison": r["metrics_json"].get("action_comparison", "not_comparable"),
                "unknown_truth_count": r["metrics_json"].get("unknown_truth_count"),
                "baseline_metrics": r["metrics_json"].get("baseline_metrics")
                if r["metrics_json"].get("evidence")
                else None,
                "candidate_metrics": r["metrics_json"].get("candidate_metrics")
                if r["metrics_json"].get("evidence")
                else None,
                "windows": r["metrics_json"].get("windows"),
            }
            for r in runs
        ],
    }


def approve_learning_proposal_db(
    session: Session,
    tenant_id: str,
    proposal_id: str,
    *,
    approved_by: str,
    role: str,
    decision_note: str = "",
) -> dict[str, Any]:
    """老板一键签认升级提案：强制校核待审状态，原子切换生效策略并写入一键回滚锚点。"""
    if role not in BOSS_APPROVAL_ROLES:
        raise PermissionError(f"403: 仅老板/管理员可签认升级提案（当前岗位：{role}）")
    if not approved_by.strip():
        raise ValueError("必须填写明确的签认人标识 approved_by")

    lock_learning(session, tenant_id)
    with session.begin_nested():
        return _approve_learning_proposal_db(
            session,
            tenant_id,
            proposal_id,
            approved_by=approved_by,
            role=role,
            decision_note=decision_note,
        )


def _approve_learning_proposal_db(
    session: Session,
    tenant_id: str,
    proposal_id: str,
    *,
    approved_by: str,
    role: str,
    decision_note: str = "",
) -> dict[str, Any]:
    """老板一键签认升级提案：强制校核待审状态，原子切换生效策略并写入一键回滚锚点。"""
    if role not in BOSS_APPROVAL_ROLES:
        raise PermissionError(f"403: 仅老板/管理员可签认升级提案（当前岗位：{role}）")
    if not approved_by.strip():
        raise ValueError("必须填写明确的签认人标识 approved_by")

    prop = (
        session.execute(
            text(
                """
                SELECT proposal_id, proposal_kind, skill_id, source_version,
                       target_version, backtest_run_id, payload_json,
                       gate_results_json, status
                FROM diag_learning_proposals
                WHERE tenant_id = :t AND proposal_id = :pid
                LIMIT 1 FOR UPDATE
                """
            ),
            {"t": tenant_id, "pid": proposal_id},
        )
        .mappings()
        .first()
    )
    if prop is None:
        raise LookupError(f"未找到进化提案 {proposal_id!r}")
    if prop["status"] != "pending_human_promotion":
        raise ValueError(
            f"提案 {proposal_id} 当前状态为 {prop['status']}，"
            "提案已失效或不在待签认集合，仅 pending_human_promotion 允许签认升级"
        )

    # 审批时二次独立复核四道门禁（防绕过回测、清空 gate_results_json 或人工改库直接晋级）
    # 注意：gate_human_signoff_ok=False 表示“尚待人工签认”，正是本次审批动作要闭合的门禁，
    # 不得视作自动化门禁失败造成审批死锁；其余必填自动化门禁必须显式为 True（严禁缺键放行）。
    gate_results = dict(prop["gate_results_json"] or {})
    if not gate_results:
        raise ValueError(
            f"提案 {proposal_id} 缺少安全门禁校验记录（gate_results_json 为空），拒绝签认"
        )
    failed_gates = [
        k
        for k, v in gate_results.items()
        if isinstance(v, bool) and v is False and k != "gate_human_signoff_ok"
    ]
    if failed_gates:
        raise ValueError(
            f"提案 {proposal_id} 存在未通过的安全门禁（{', '.join(failed_gates)}），拒绝签认"
        )
    if isinstance(gate_results.get("passed"), bool) and not gate_results["passed"]:
        raise ValueError(f"提案 {proposal_id} 综合门禁未通过，拒绝签认")

    prop_kind = str(prop["proposal_kind"])
    if prop_kind in ("threshold_tuning", "candidate_case_pack"):
        trio_a = (
            gate_results.get("gate_backtest_ok") is True
            and (
                gate_results.get("regression_status") == "not_run"
                or gate_results.get("gate_regression_ok") is True
            )
            and gate_results.get("gate_hygiene_ok") is True
        )
        trio_b = (
            (
                gate_results.get("gate_1_time_split_backtest") is True
                or gate_results.get("gate_1_sample_and_improvement") is True
            )
            and (
                gate_results.get("gate_2_param_bounds_and_recall_guard") is True
                or gate_results.get("gate_2_regression_zero_break") is True
            )
            and gate_results.get("gate_3_safety_and_desensitized") is True
        )
        if not (trio_a or trio_b):
            raise ValueError(
                f"提案 {proposal_id} 缺少必填自动化门禁通过证明"
                "（须有回测、候选检查和脱敏记录），拒绝签认"
            )
    elif prop_kind == "new_tool_incubation":
        hyg_ok = (
            gate_results.get("hygiene_ok") is True or gate_results.get("gate_hygiene_ok") is True
        )
        if not hyg_ok or bool(gate_results.get("hygiene_issues")):
            raise ValueError(f"提案 {proposal_id} 缺少脱敏与合规门禁通过证明，拒绝签认")

    skill_id = str(prop["skill_id"])
    target_ver = str(prop["target_version"])
    payload = dict(prop["payload_json"] or {})
    if contains_sensitive_sales_keys(payload):
        raise ValueError(f"提案 {proposal_id} 载荷包含受限敏感财务键，拒绝签认")
    bt_run_id = str(prop.get("backtest_run_id") or "").strip()
    if prop_kind in ("threshold_tuning", "candidate_case_pack") and bt_run_id:
        bt_status = session.execute(
            text(
                "SELECT gate_status FROM diag_backtest_runs"
                " WHERE tenant_id = :t AND run_id = :rid LIMIT 1"
            ),
            {"t": tenant_id, "rid": bt_run_id},
        ).scalar_one_or_none()
        if bt_status is None or str(bt_status) != "passed":
            raise ValueError(
                f"提案 {proposal_id} 关联回测 {bt_run_id} 不存在或状态为 {bt_status!r}，"
                "需 passed 才允许签认"
            )
    new_params = dict(payload.get("params") or {})

    # 仅阈值调优与案例学习包直接写入本地生效策略版本；新工具孵化签认后标记就绪待同步知识库母库
    rollback_anchor = str(prop["source_version"])
    if prop["proposal_kind"] in ("threshold_tuning", "candidate_case_pack"):
        prev = load_active_skill_policy_db(session, tenant_id, skill_id)
        # 乐观锁 CAS 校验：防止并发/同版本号提案互相静默覆盖参数或写出自环回滚锚点
        if str(prop["source_version"]) != prev.version:
            raise ValueError(
                f"版本冲突：提案 {proposal_id} 基于基线 {prop['source_version']} 生成，"
                f"当前生效版本已变更为 {prev.version}；请先重新执行时间切分回测后再审批"
            )
        rollback_anchor = prev.version
        if target_ver == rollback_anchor:
            raise ValueError(f"非法目标版本号：target_version ({target_ver}) 不得与回滚锚点相同")
        issue = _approval_issue(session, tenant_id, dict(prop))
        if issue:
            raise ValueError(issue)
        # 若此前尚未留存基线版本记录，先补记一条非激活的基线版本方便一键回滚还原原参数
        session.execute(
            text(
                """
                INSERT INTO diag_skill_policy_versions (
                    tenant_id, skill_id, version, is_active, params_json,
                    approved_by, deactivated_at
                )
                VALUES (:t, :sid, :ver, FALSE, CAST(:pj AS jsonb), 'system_baseline', now())
                ON CONFLICT (tenant_id, skill_id, version) DO NOTHING
                """
            ),
            {
                "t": tenant_id,
                "sid": skill_id,
                "ver": prev.version,
                "pj": json.dumps(prev.params, ensure_ascii=False),
            },
        )
        session.execute(
            text(
                """
                UPDATE diag_skill_policy_versions
                SET is_active = FALSE, deactivated_at = now()
                WHERE tenant_id = :t AND skill_id = :sid AND is_active = TRUE
                """
            ),
            {"t": tenant_id, "sid": skill_id},
        )
        merged_params = {**prev.params, **new_params}
        created = session.scalar(
            text(
                """
                INSERT INTO diag_skill_policy_versions (
                    tenant_id, skill_id, version, is_active, params_json,
                    promoted_from_proposal_id, rollback_to_version, approved_by
                )
                VALUES (
                    :t, :sid, :ver, TRUE, CAST(:pj AS jsonb),
                    :pid, :rb, :aby
                )
                ON CONFLICT (tenant_id, skill_id, version) DO NOTHING
                RETURNING 1
                """
            ),
            {
                "t": tenant_id,
                "sid": skill_id,
                "ver": target_ver,
                "pj": json.dumps(merged_params, ensure_ascii=False),
                "pid": proposal_id,
                "rb": rollback_anchor,
                "aby": approved_by.strip(),
            },
        )
        if created is None:
            raise ValueError("候选版本号已被签认，需重新回测")

    else:
        issue = _approval_issue(session, tenant_id, dict(prop))
        if issue:
            raise ValueError(issue)
    gate_results["gate_human_signoff_ok"] = True
    if "gate_4_human_signoff_pending" in gate_results:
        gate_results["gate_4_human_signoff_pending"] = False
    session.execute(
        text(
            """
            UPDATE diag_learning_proposals
            SET status = 'promoted_with_rollback_anchor',
                approved_by = :aby,
                approved_at = now(),
                decision_note = :note,
                rollback_to_version = :rb,
                gate_results_json = CAST(:gj AS jsonb),
                updated_at = now()
            WHERE tenant_id = :t AND proposal_id = :pid
            """
        ),
        {
            "t": tenant_id,
            "pid": proposal_id,
            "aby": approved_by.strip(),
            "note": decision_note.strip()[:300],
            "rb": None if prop_kind == "new_tool_incubation" else rollback_anchor,
            "gj": json.dumps(gate_results, ensure_ascii=False),
        },
    )
    activated = prop_kind != "new_tool_incubation"
    return {
        "proposal_id": proposal_id,
        "proposal_kind": str(prop["proposal_kind"]),
        "skill_id": skill_id,
        "status": "promoted_with_rollback_anchor" if activated else "incubation_confirmed",
        "policy_activated": activated,
        "active_version": target_ver if activated else None,
        "rollback_to_version": rollback_anchor if activated else None,
        "approved_by": approved_by.strip(),
    }


def reject_learning_proposal_db(
    session: Session,
    tenant_id: str,
    proposal_id: str,
    *,
    actor_id: str,
    role: str,
    decision_note: str = "",
) -> dict[str, Any]:
    """老板驳回进化提案（保持现有规则不变）。"""
    if role not in BOSS_APPROVAL_ROLES:
        raise PermissionError(f"403: 仅老板/管理员可驳回进化提案（当前岗位：{role}）")

    lock_learning(session, tenant_id)
    res = session.execute(
        text(
            """
            UPDATE diag_learning_proposals
            SET status = 'rejected',
                approved_by = :aid,
                approved_at = now(),
                decision_note = :note,
                updated_at = now()
            WHERE tenant_id = :t
              AND proposal_id = :pid
              AND status IN ('pending_human_promotion', 'blocked_insufficient_data')
            RETURNING 1
            """
        ),
        {
            "t": tenant_id,
            "pid": proposal_id,
            "aid": actor_id.strip() or "boss",
            "note": decision_note.strip()[:300],
        },
    ).first()
    if res is None:
        raise LookupError(f"未找到可驳回的待审提案 {proposal_id!r}")
    return {"proposal_id": proposal_id, "status": "rejected", "decision_note": decision_note}


def rollback_skill_policy_db(
    session: Session,
    tenant_id: str,
    skill_id: str,
    *,
    actor_id: str,
    role: str,
    reason: str = "",
) -> dict[str, Any]:
    """老板一键回滚某技能策略至上一稳定版本锚点。"""
    if role not in BOSS_APPROVAL_ROLES:
        raise PermissionError(f"403: 仅老板/管理员可执行策略回滚（当前岗位：{role}）")

    lock_learning(session, tenant_id)
    cur = (
        session.execute(
            text(
                """
                SELECT version, rollback_to_version, promoted_from_proposal_id
                FROM diag_skill_policy_versions
                WHERE tenant_id = :t AND skill_id = :sid AND is_active = TRUE
                LIMIT 1
                """
            ),
            {"t": tenant_id, "sid": skill_id},
        )
        .mappings()
        .first()
    )
    if cur is None or not cur["rollback_to_version"]:
        raise ValueError(f"技能 {skill_id} 当前无可回滚版本锚点")

    from_ver = str(cur["version"])
    target_ver = str(cur["rollback_to_version"])
    prop_id = cur["promoted_from_proposal_id"]

    session.execute(
        text(
            """
            UPDATE diag_skill_policy_versions
            SET is_active = FALSE, deactivated_at = now()
            WHERE tenant_id = :t AND skill_id = :sid AND is_active = TRUE
            """
        ),
        {"t": tenant_id, "sid": skill_id},
    )
    restored = session.execute(
        text(
            """
            UPDATE diag_skill_policy_versions
            SET is_active = TRUE, deactivated_at = NULL
            WHERE tenant_id = :t AND skill_id = :sid AND version = :ver
            RETURNING 1
            """
        ),
        {"t": tenant_id, "sid": skill_id, "ver": target_ver},
    ).first()
    if restored is None:
        session.execute(
            text(
                """
                INSERT INTO diag_skill_policy_versions (
                    tenant_id, skill_id, version, is_active, params_json, approved_by
                )
                VALUES (:t, :sid, :ver, TRUE, '{}'::jsonb, :aid)
                """
            ),
            {"t": tenant_id, "sid": skill_id, "ver": target_ver, "aid": actor_id},
        )
    if prop_id:
        session.execute(
            text(
                """
                UPDATE diag_learning_proposals
                SET status = 'rolled_back',
                    rolled_back_by = :aid,
                    rolled_back_at = now(),
                    decision_note = CASE
                        WHEN :rsn <> '' THEN :rsn
                        ELSE decision_note
                    END,
                    updated_at = now()
                WHERE tenant_id = :t AND proposal_id = :pid
                """
            ),
            {"t": tenant_id, "pid": prop_id, "aid": actor_id, "rsn": reason.strip()[:300]},
        )

    return {
        "skill_id": skill_id,
        "rolled_back_from": from_ver,
        "restored_version": target_ver,
        "actor_id": actor_id,
        "reason": reason.strip(),
    }


_STRUCTURAL_EXPORT_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "source_system",
        "target_kb_endpoint",
        "pack_kind",
        "proposal_kind",
        "skill_id",
        "tool_id",
        "broken_stage",
        "channel_pattern",
        "lesson_kind",
        "usage",
        "status",
        "ontology_layer",
        "strategy_domain",
        "knowledge_form",
        "category_l1_code",
        "channel_l1_code",
        "scale_band_coarse",
        "city_tier_3band",
        "erp_family",
    }
)


def _scrub_master_terms_ci(text_val: str, master_terms: list[str]) -> str:
    """按 NFKC + 大小写无关口径替换主数据词项（与 scan_export_text_fail_closed 对齐）。"""
    import re as _re
    import unicodedata as _ud

    cleaned = _ud.normalize("NFKC", text_val)
    for term in master_terms:
        t = _ud.normalize("NFKC", str(term or "")).strip()
        if len(t) < 2:
            continue
        if t.isascii() and t.isalnum() and len(t) <= 4:
            pat = _re.compile(r"(?<![A-Za-z0-9])" + _re.escape(t) + r"(?![A-Za-z0-9])", _re.I)
        else:
            pat = _re.compile(_re.escape(t), _re.I)
        cleaned = pat.sub("[已脱敏]", cleaned)
    return cleaned


def _sanitize_export_value(
    value: Any, *, master_terms: list[str], _field_key: str | None = None
) -> Any:
    """递归脱敏导出包中的全部自由文本字符串，固定协议结构字段免遭短 ASCII 用户名误伤。"""
    if isinstance(value, str):
        if _field_key in _STRUCTURAL_EXPORT_KEYS:
            return value
        cleaned = _scrub_master_terms_ci(_scrub_blindspot_text(value), master_terms)
        from shangmao.diagnosis.kb_feedback_v3 import scan_export_text_fail_closed

        reasons = scan_export_text_fail_closed(
            cleaned, master_terms=master_terms, max_chars=10000
        )
        if "pii_or_path_detected" in reasons or "master_entity_leak" in reasons:
            raise PermissionError(
                "跨端知识库回流包命中 PII 或主数据实名残留，已 Fail-Closed 阻断导出"
            )
        return cleaned
    if isinstance(value, dict):
        return {
            k: _sanitize_export_value(v, master_terms=master_terms, _field_key=str(k))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_export_value(v, master_terms=master_terms, _field_key=_field_key)
            for v in value
        ]
    return value


def export_desensitized_kb_sync_pack_db(
    session: Session,
    tenant_id: str,
    *,
    role: str = "boss",
    mark_exported: bool = False,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """导出严格脱敏跨端回流包（1:1 对齐知识库 /v1/skills/incubations，零客户真名与金额）。"""
    from shangmao.config import config_directory
    from shangmao.diagnosis.kb_feedback_v3 import (
        check_kb_feedback_export_gate,
        collect_tenant_master_terms_db,
    )

    resolved_cfg = config_dir if config_dir is not None else config_directory()
    check_kb_feedback_export_gate(tenant_id, config_dir=resolved_cfg)
    if role not in BOSS_APPROVAL_ROLES:
        raise PermissionError(f"403: 仅老板/管理员可导出脱敏知识库回流包（当前岗位：{role}）")

    master_terms = collect_tenant_master_terms_db(session, tenant_id)

    rows = (
        session.execute(
            text(
                """
                SELECT proposal_id, proposal_kind, skill_id, payload_json, status
                FROM diag_learning_proposals
                WHERE tenant_id = :t
                  AND proposal_kind IN ('new_tool_incubation', 'candidate_case_pack')
                  AND status IN ('pending_human_promotion', 'promoted_with_rollback_anchor')
                ORDER BY created_at DESC, id DESC
                LIMIT 30
                """
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )

    kb_incubations: list[dict[str, Any]] = []
    generic_lessons: list[dict[str, Any]] = []
    exported_ids: list[str] = []

    for r in rows:
        payload = dict(r["payload_json"] or {})
        if r["proposal_kind"] == "new_tool_incubation":
            kb_item = payload.get("kb_incubation_payload")
            if isinstance(kb_item, dict):
                # 二次纵深脱敏，递归覆盖所有 dict 值与 list 元素，绝无 PII/实名/金额泄露
                safe_item = _sanitize_export_value(kb_item, master_terms=master_terms)
                kb_incubations.append(safe_item)
                exported_ids.append(str(r["proposal_id"]))
        elif r["proposal_kind"] == "candidate_case_pack":
            lp = payload.get("learning_pack")
            if isinstance(lp, dict):
                for c in lp.get("candidate_cases") or []:
                    if not isinstance(c, dict):
                        continue
                    generic_lessons.append(
                        {
                            "skill_id": str(c.get("skill_id") or r["skill_id"]),
                            "broken_stage": str(c.get("broken_stage") or ""),
                            "channel_pattern": str(c.get("channel_pattern") or ""),
                            "lesson_kind": str(c.get("lesson_kind") or "counter_example"),
                            "usage": "hypothesis_only",
                            "is_fact_override": False,
                            "candidate_explanation": str(
                                _sanitize_export_value(
                                    str(c.get("candidate_explanation") or ""),
                                    master_terms=master_terms,
                                )
                            ),
                        }
                    )
                exported_ids.append(str(r["proposal_id"]))

    if mark_exported and exported_ids:
        session.execute(
            text(
                """
                UPDATE diag_learning_proposals
                SET kb_exported_at = now(), updated_at = now()
                WHERE tenant_id = :t AND proposal_id = ANY(:pids)
                """
            ),
            {"t": tenant_id, "pids": exported_ids},
        )

    out: dict[str, Any] = {
        "schema_version": "2.0.0",
        "source_system": "shangmao_bot_desensitized_flywheel",
        "auto_applied": False,
        "target_kb_endpoint": "/v1/skills/incubations",
        "privacy_guarantee": (
            "零客户真名、零门店真名、零价格/毛利/合同金额、零个人联系方式；"
            "仅输出脱敏机制方法论。"
        ),
        "incubation_proposals": kb_incubations,
        "generic_mechanism_lessons": generic_lessons,
    }
    # 最终全量递归脱敏与敏感字段防线核查
    out = _sanitize_export_value(out, master_terms=master_terms)
    if contains_sensitive_sales_keys(out):
        raise PermissionError("跨端知识库回流包命中敏感字段防线，已 Fail-Closed 阻断导出")
    return out
