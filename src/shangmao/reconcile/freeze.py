"""冻结快照与跨月反过账差异披露。

报数只认 metric_frozen_snapshots；月底重算与冻结值不一致且超阈值时，
写 metric_recalc_diffs 并列出变动原单（changed_doc_ids），绝不静默改数。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile import metrics
from shangmao.reconcile.calendar_evidence import calendar_evidence

DIFF_DISCLOSE_THRESHOLD_CENTS = 1  # 任何分毫差异都披露；阈值留给业务调


class FrozenConflict(RuntimeError):
    """期间已冻结：必须先 recalc_and_disclose 披露差异，不得静默覆盖。"""


def freeze_period(
    session: Session, tenant: str, metric_name: str, period: str,
    period_start: str, period_end: str, cutoff_at: str,
    *, reported_net_sales_cents: int | None = None,
) -> int:
    """只冻结完整自然月。进场独立报表数可选，只留核对结果，不建外部数表。"""
    existing = session.execute(
        text(
            "SELECT value_cents FROM metric_frozen_snapshots"
            " WHERE tenant_id = :t AND metric_name = :m AND period = :p"
        ),
        {"t": tenant, "m": metric_name, "p": period},
    ).scalar()
    if existing is not None:
        raise FrozenConflict(
            f"{metric_name}/{period} 已冻结（{existing}），改数须走 recalc_and_disclose")
    start = date.fromisoformat(period_start)
    end = (start.replace(day=1) + timedelta(days=32)).replace(day=1)
    if start.day != 1 or period != period_start[:7] or str(end) != period_end:
        raise ValueError("月结冻结必须覆盖所选完整自然月，止日为下月一日（不含）")
    evidence = calendar_evidence(session, tenant, period_start, period_end, cutoff_at=cutoff_at)
    if evidence.issues:
        raise ValueError(f"无法冻结 {metric_name}/{period}：{'，'.join(evidence.issues)}")
    cutoff = datetime.fromisoformat(cutoff_at)
    if cutoff.tzinfo is None or cutoff.astimezone(ZoneInfo("Asia/Shanghai")).replace(
        tzinfo=None
    ) < datetime.combine(end, datetime.min.time()) - timedelta(seconds=1):
        raise ValueError("冻结截点须含时区且不早于该月上海时间最后一秒")
    if reported_net_sales_cents is not None and (
        metric_name != "net_sales" or type(reported_net_sales_cents) is not int
    ):
        raise ValueError("独立净销控制数只用于净销冻结，须为整数分")
    value, coverage = _compute(
        session, tenant, metric_name, period_start, period_end, cutoff_at=cutoff_at
    )
    snapshot: dict[str, object] = dict(coverage or {})
    snapshot["period_coverage"] = evidence.proof()
    if reported_net_sales_cents is not None:
        if value != reported_net_sales_cents:
            raise ValueError(f"独立净销差异 {value - reported_net_sales_cents} 分")
        snapshot["independent_match"] = True
    session.execute(
        text(
            "INSERT INTO metric_frozen_snapshots"
            " (tenant_id, metric_name, period, value_cents, cutoff_at, cost_coverage)"
            " VALUES (:t, :m, :p, :v, CAST(:c AS timestamptz), :cov)"
        ),
        {"t": tenant, "m": metric_name, "p": period, "v": value, "c": cutoff_at,
         "cov": Jsonb(snapshot)},
    )
    return value


def _compute(
    session: Session, tenant: str, metric_name: str, ps: str, pe: str,
    *, cutoff_at: str | None = None,
) -> tuple[int, dict[str, int] | None]:
    if metric_name == "net_sales":
        return metrics.net_sales_cents(session, tenant, ps, pe, cutoff_at=cutoff_at), None
    if metric_name == "gross_profit_one":
        value, missing, revenue = metrics.gross_profit_one_cents(
            session, tenant, ps, pe, cutoff_at=cutoff_at
        )
        covered, _ = metrics.gross_profit_one_coverage_counts(
            session, tenant, ps, pe, cutoff_at=cutoff_at
        )
        return value, {
            "missing_cost_lines": missing,
            "excluded_revenue_cents": revenue,
            "covered_cost_lines": covered,
            "all_cost_missing": bool(missing > 0 and covered == 0),
        }
    raise ValueError(f"未知冻结指标: {metric_name}")


@dataclass
class RecalcDisclosure:
    metric_name: str
    period: str
    old_value_cents: int
    new_value_cents: int
    changed_doc_ids: list[int]
    disclosed: bool
    changed_doc_refs: list[str] = field(default_factory=list)


def recalc_and_disclose(
    session: Session, tenant: str, metric_name: str, period: str,
    period_start: str, period_end: str,
    *, threshold_cents: int = DIFF_DISCLOSE_THRESHOLD_CENTS,
) -> RecalcDisclosure | None:
    """跨月重算。无冻结值或差异未超阈值 -> None；否则写披露记录。"""
    frozen = session.execute(
        text(
            "SELECT value_cents, frozen_at, cost_coverage FROM metric_frozen_snapshots"
            " WHERE tenant_id = :t AND metric_name = :m AND period = :p"
        ),
        {"t": tenant, "m": metric_name, "p": period},
    ).first()
    if frozen is None:
        return None
    old_value = int(frozen[0])
    # 冻结的日历凭据不属于成本，不能凭新增字段制造差异或给旧冻结追授证明。
    old_cost = dict(frozen[2] or {})
    old_proof = old_cost.pop("period_coverage", None)
    old_cost.pop("independent_match", None)
    if old_proof is not None:
        if (old_proof.get("start"), old_proof.get("end")) != (period_start, period_end):
            raise ValueError("重算期间必须与原冻结期间完全相同")
        current = calendar_evidence(session, tenant, period_start, period_end)
        if current.issues:
            raise ValueError("无法重算，" + "，".join(current.issues))
    new_value, coverage = _compute(session, tenant, metric_name, period_start, period_end)
    if abs(new_value - old_value) < threshold_cents and (coverage or {}) == old_cost:
        return None

    changed = session.execute(
        text(
            """
SELECT 'sales_order', order_id, doc_no FROM std_sales_orders
WHERE tenant_id = :t AND business_date >= :ps AND business_date < :pe
  AND (synced_at > :fa OR corrected_at > :fa)
UNION ALL
SELECT 'return', return_id, doc_no FROM std_returns
WHERE tenant_id = :t AND business_date >= :ps AND business_date < :pe
  AND (synced_at > :fa OR corrected_at > :fa)
ORDER BY 1, 2
"""
        ),
        {"t": tenant, "ps": period_start, "pe": period_end, "fa": frozen[1]},
    ).all()
    doc_ids = [int(row[1]) for row in changed if row[0] == "sales_order"]
    doc_refs = [f"{kind}:{doc_no}" for kind, _, doc_no in changed]
    # 重算后独立控制数必须重新核对，不沿用旧签收。保留原始期间证据供复核。
    updated: dict[str, object] = dict(coverage or {})
    if old_proof is not None:
        updated["period_coverage"] = old_proof
    new_coverage = Jsonb(updated) if updated else None
    session.execute(
        text(
            "INSERT INTO metric_recalc_diffs"
            " (tenant_id, metric_name, period, old_value_cents, new_value_cents, changed_doc_ids,"
            "  changed_doc_refs, old_cost_coverage, new_cost_coverage)"
            " VALUES (:t, :m, :p, :ov, :nv, :ids, :refs, :old_cov, :cov)"
        ),
        {"t": tenant, "m": metric_name, "p": period,
         "ov": old_value, "nv": new_value, "ids": doc_ids, "refs": doc_refs,
         "old_cov": Jsonb(frozen[2]) if frozen[2] is not None else None, "cov": new_coverage},
    )
    # 披露留痕后才允许刷新冻结值，新旧两数与变动原单永久可查
    session.execute(
        text(
            "UPDATE metric_frozen_snapshots SET value_cents = :nv,"
            " cost_coverage = :cov, frozen_at = now()"
            " WHERE tenant_id = :t AND metric_name = :m AND period = :p"
        ),
        {"t": tenant, "m": metric_name, "p": period, "nv": new_value, "cov": new_coverage},
    )
    return RecalcDisclosure(metric_name, period, old_value, new_value, doc_ids, True, doc_refs)
