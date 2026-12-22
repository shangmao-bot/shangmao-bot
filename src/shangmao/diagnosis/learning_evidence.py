"""学习回测只使用完整、可追溯的本地观察窗。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.calendar_evidence import calendar_evidence


def learning_windows(
    session: Session, tenant_id: str, start: date, cut: date, end: date
) -> dict[str, Any]:
    """切分日属于历史窗。声明最小粒度是租户和导出来源，不能跨来源拼成完整日历。"""
    tomorrow = timedelta(days=1)
    history = calendar_evidence(session, tenant_id, str(start), str(cut + tomorrow))
    outcome = calendar_evidence(session, tenant_id, str(cut + tomorrow), str(end + tomorrow))
    # 单据有 source_system，覆盖表只有 batch_id。逐导出方确认每个域都覆盖两窗，
    # 共用导出方且无法区分多个账源时，不能把一方的无交易推断到另一方。
    scope = session.execute(
        text("""
        WITH sources AS (
            SELECT b.exporter_name, count(DISTINCT o.source_system) AS systems
            FROM std_sales_orders o JOIN sync_batches b USING (tenant_id, batch_id)
            WHERE o.tenant_id=:t AND o.business_date BETWEEN :start AND :end
              AND o.order_status='confirmed' AND NOT o.is_reversal
            GROUP BY b.exporter_name
        ), latest AS (
            SELECT DISTINCT ON (b.exporter_name,c.domain,c.business_date)
                   b.exporter_name, c.domain,c.business_date,
                   c.status='complete' AND c.business_date <=
                     (b.data_cutoff_at AT TIME ZONE 'Asia/Shanghai')::date AS ok
            FROM sync_batch_coverage c JOIN sync_batches b USING (tenant_id, batch_id)
            WHERE c.tenant_id=:t AND c.business_date BETWEEN :start AND :end
              AND c.domain IN ('sales_lines','returns')
            ORDER BY b.exporter_name,c.domain,c.business_date,c.coverage_id DESC
        )
        SELECT s.systems,
               count(*) FILTER (WHERE l.ok AND l.business_date <= :cut),
               count(*) FILTER (WHERE l.ok AND l.business_date > :cut)
        FROM sources s LEFT JOIN latest l USING (exporter_name)
        GROUP BY s.exporter_name,s.systems
    """),
        {"t": tenant_id, "start": start, "cut": cut, "end": end},
    ).all()
    reasons: list[str] = []
    if history.issues:
        reasons.append("历史窗销售或售后未逐日核全")
    if outcome.issues:
        reasons.append("观察窗销售或售后未逐日核全")
    if any(k != 1 for k, _, _ in scope):
        reasons.append("同一导出方的多个销售来源缺少分账覆盖证明")
    if any(h != 2 * ((cut - start).days + 1) or o != 2 * (end - cut).days for _, h, o in scope):
        reasons.append("销售来源未独立覆盖完整历史窗和观察窗")
    return {
        "history_start": str(start),
        "history_end": str(cut),
        "outcome_start": str(cut + tomorrow),
        "outcome_end": str(end),
        "history_issues": list(history.issues),
        "outcome_issues": list(outcome.issues),
        "source_count": len(scope),
        "exclusion_reasons": reasons,
        "covered": not reasons,
    }


# 每次改变样本、打分、门禁定义时更新。旧结论仍保留原证据，不继承签认资格。
EVALUATION_VERSION = "observed-windows-v1"
THRESHOLD = "threshold_tuning"
CASES = "candidate_case_pack"


def fingerprint(data: Any) -> str:
    body = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def ledger_version(session: Session, tenant_id: str, start: date, end: date) -> str:
    """按日归并有序的单据、行、门店归属与覆盖版本。金额、名称和原始单据均不进入回测表。"""
    rows = session.execute(
        text("""
        WITH facts AS (
            SELECT o.business_date AS d, 1 AS k, o.order_id AS doc, l.line_id AS line,
                jsonb_build_array(o.source_system,o.order_status,o.is_reversal,o.original_doc_id,
                    o.billing_customer_id,o.delivery_store_id,v.canonical_key,
                    o.batch_id,l.product_id,l.base_qty,l.is_free_gift) AS content
            FROM std_sales_orders o
            LEFT JOIN std_sales_order_lines l USING(tenant_id,order_id)
            LEFT JOIN v_canonical_customers v ON v.tenant_id=o.tenant_id
              AND v.customer_id=coalesce(o.delivery_store_id,o.billing_customer_id)
            WHERE o.tenant_id=:t AND o.business_date BETWEEN :lo AND :hi
            UNION ALL
            SELECT r.business_date, 2, r.return_id, l.line_id,
                jsonb_build_array(r.return_status,r.is_reversal,r.original_doc_id,
                    r.batch_id,r.customer_id,r.return_kind,l.product_id,l.base_qty,l.is_free_gift)
            FROM std_returns r LEFT JOIN std_return_lines l USING(tenant_id,return_id)
            WHERE r.tenant_id=:t AND r.business_date BETWEEN :lo AND :hi
            UNION ALL
            SELECT c.business_date, 3, c.coverage_id, NULL,
                jsonb_build_array(c.domain,c.status,c.batch_id,b.exporter_name,
                    b.batch_hash,extract(epoch FROM b.data_cutoff_at))
            FROM sync_batch_coverage c JOIN sync_batches b USING(tenant_id,batch_id)
            WHERE c.tenant_id=:t AND c.business_date BETWEEN :lo AND :hi
              AND c.domain IN ('sales_lines','returns')
        )
        SELECT d, encode(sha256(convert_to(
          string_agg(jsonb_build_array(k,doc,line,content)::text, E'\\n' ORDER BY k,doc,line),
          'UTF8')), 'hex')
        FROM facts GROUP BY d ORDER BY d
    """),
        {"t": tenant_id, "lo": start, "hi": end},
    )
    return fingerprint([(str(d), v) for d, v in rows])


def lock_learning(session: Session, tenant_id: str) -> None:
    """同租户的重算、签认、驳回与回滚串行，锁随调用方事务释放。"""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('diag-learning:' || :t, 0))"),
        {"t": tenant_id},
    )


@dataclass(frozen=True)
class LearningRun:
    kind: str
    skill: str
    baseline: str
    candidate: str
    cutoff: date
    as_of: date
    minimum: int
    input_version: str
    metrics: dict[str, Any]
    payload: dict[str, Any]
    gates: dict[str, Any]
    title: str
    summary: str
    status: str | None

    @property
    def count(self) -> int:
        key = "evaluated_stores" if self.kind == THRESHOLD else "sample_count"
        return int(self.metrics[key])

    def evidence(self, tenant_id: str) -> dict[str, Any]:
        proof = {
            "evaluation_version": EVALUATION_VERSION,
            "kind": self.kind,
            "as_of_date": str(self.as_of),
            "minimum": self.minimum,
            "input_version": self.input_version,
        }
        return {
            **proof,
            "fingerprint": fingerprint(
                [
                    tenant_id,
                    proof,
                    self.skill,
                    self.baseline,
                    self.candidate,
                    self.cutoff,
                    self.metrics,
                    self.payload,
                    self.gates,
                    self.status,
                ]
            ),
        }

    def keys(self, tenant_id: str, previous: str | None) -> tuple[str, str]:
        # A→B→A 仍是三次不同审议，不能复活第一次的签认入口。
        suffix = f"{self.cutoff}-{fingerprint([self.evidence(tenant_id), previous])[:32]}"
        if self.kind == THRESHOLD:
            return f"BT-ERP-CHURN-{suffix}", f"PROP-THRESH-CHURN-{suffix}"
        return f"BT-FB-{suffix}", f"PROP-CASE-{suffix}"


def latest_run(
    session: Session, tenant_id: str, skill: str, kind: str, *, until: date | None = None
) -> dict[str, Any] | None:
    """按评估截止日和记录顺序取最新版本，包括失败和证据不足。历史回跑不挤掉更新的评估。"""
    row = (
        session.execute(
            text("""
        SELECT run_id,skill_id,baseline_version,candidate_version,cutoff_date,
               gate_status,evaluated_count,metrics_json,candidate_params_json
        FROM diag_backtest_runs
        WHERE tenant_id=:t AND skill_id=:skill
          AND metrics_json->'evidence'->>'kind'=:kind
          AND (CAST(:until AS text) IS NULL OR
               metrics_json->'evidence'->>'as_of_date' <= CAST(:until AS text))
        ORDER BY metrics_json->'evidence'->>'as_of_date' DESC NULLS LAST, id DESC LIMIT 1
    """),
            {"t": tenant_id, "skill": skill, "kind": kind, "until": str(until) if until else None},
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None
