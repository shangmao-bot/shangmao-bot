"""驾驶舱工作台 WO-28C 轻交互本体闭环与波动归因查询/执行层。

硬规则：
1. 全部查询与受控写操作在调用者 rls_session 内执行；
2. 挂起/发现/规则预览限 STAFF_ROLE_SET；确认/撤销/回放限 boss/finance/admin 且非 Demo；
3. confirm_rule / revoke_rule 单向先写 events.jsonl 再投影 PG；
4. replay_quarantine(on_frozen="disclose") 遇冻结期只披露差异，绝不静默改数；
5. attribution 在 caller rls_session 内计算，严格区分 verified_facts 与 unverified_causes。
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, _disclosure_out, make_detail_issuer_url
from shangmao.api.cockpit_schemas import (
    ConfirmRuleRequest,
    PreviewRuleRequest,
    RevokeRuleRequest,
)
from shangmao.config import config_directory, template_dir
from shangmao.instance import events_log_path
from shangmao.ontology.attribution import fact_attribution
from shangmao.ontology.links import (
    confirm_rule,
    discover_candidates,
    preview_rule,
    revoke_rule,
)
from shangmao.ontology.quarantine import list_quarantine_rows, replay_quarantine
from shangmao.telemetry.pilot_metrics import log_event


def _require_instance_dir(config_dir: Path | None) -> Path:
    """拒绝向仓库内置只读模板目录（及其子目录）写入规则或回放副作用。"""
    folder = config_directory(config_dir).resolve()
    tpl = template_dir().resolve()
    if folder == tpl or tpl in folder.parents:
        raise PermissionError("禁止向只读模板目录写入：请配置独立企业实例目录（SMB_CONFIG_DIR）")
    return folder


def query_quarantine(
    session: Session,
    viewer: ViewerContext,
    *,
    status: str = "pending",
    limit: int = 50,
) -> dict[str, Any]:
    rows = list_quarantine_rows(session, viewer.tenant_id, status=status, limit=limit)
    out_rows: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        if item.get("created_at") is not None:
            item["created_at"] = str(item["created_at"])
        out_rows.append(item)
    return {"status": status, "count": len(out_rows), "rows": out_rows}


def query_discover(
    session: Session,
    viewer: ViewerContext,
    *,
    focus: Literal["quarantine", "merges", "links", "parties"] | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    rep = discover_candidates(session, viewer.tenant_id, role=viewer.role, focus=focus, limit=limit)
    rules_rows = [
        {
            "rule_id": str(r["rule_id"]),
            "rule_version": int(r["rule_version"]),
            "link_type": str(r["link_type"]),
            "matcher_kind": str(r["matcher_kind"]),
            "rule_spec": dict(r["rule_spec"] or {}),
            "status": str(r["status"]),
            "evidence_ref": str(r["evidence_ref"]),
            "confirmed_by": str(r["confirmed_by"]),
            "confirmed_at": str(r["confirmed_at"]),
        }
        for r in session.execute(
            text(
                "SELECT rule_id, rule_version, link_type, matcher_kind, rule_spec,"
                "       status, evidence_ref, confirmed_by, confirmed_at::text"
                " FROM ont_link_rules WHERE tenant_id = :t"
                " ORDER BY confirmed_at DESC, rule_id, rule_version DESC LIMIT 50"
            ),
            {"t": viewer.tenant_id},
        )
        .mappings()
        .all()
    ]
    return {
        "tenant_id": rep.tenant_id,
        "focus": rep.focus,
        "rule_candidates": [asdict(rc) for rc in rep.rule_candidates],
        "instance_exceptions": [asdict(ex) for ex in rep.instance_exceptions],
        "unmapped_parties": rep.unmapped_parties,
        "merge_candidates": rep.merge_candidates,
        "quarantine_summary": rep.quarantine_summary,
        "existing_rules": rules_rows,
    }


def query_preview_rule(
    session: Session, viewer: ViewerContext, req: PreviewRuleRequest
) -> dict[str, Any]:
    pv = preview_rule(
        session,
        viewer.tenant_id,
        req.rule_spec,
        role=viewer.role,
        sample_size=req.sample_size,
    )
    return {
        "rule_spec": pv.rule_spec,
        "matched_count": pv.matched_count,
        "conflict_count": pv.conflict_count,
        "samples": pv.samples,
        "conflicts": pv.conflicts,
    }


def execute_confirm_rule(
    session: Session,
    viewer: ViewerContext,
    config_dir: Path | None,
    req: ConfirmRuleRequest,
) -> dict[str, Any]:
    log_path = events_log_path(_require_instance_dir(config_dir))
    res = confirm_rule(
        session,
        log_path,
        viewer.tenant_id,
        req.rule_id,
        req.rule_spec,
        role=viewer.role,
        actor=viewer.user_id,
        evidence=req.evidence,
    )
    log_event(
        session,
        viewer.tenant_id,
        "cockpit_confirm_rule",
        actor=viewer.user_id,
        payload={
            "rule_id": res.rule_id,
            "rule_version": res.rule_version,
            "confirmed_count": res.confirmed_count,
        },
    )
    return asdict(res)


def execute_revoke_rule(
    session: Session,
    viewer: ViewerContext,
    config_dir: Path | None,
    req: RevokeRuleRequest,
) -> dict[str, Any]:
    log_path = events_log_path(_require_instance_dir(config_dir))
    revoked_count = revoke_rule(
        session,
        log_path,
        viewer.tenant_id,
        req.rule_id,
        role=viewer.role,
        actor=viewer.user_id,
        reason=req.reason,
        rule_version=req.rule_version,
    )
    log_event(
        session,
        viewer.tenant_id,
        "cockpit_revoke_rule",
        actor=viewer.user_id,
        payload={
            "rule_id": req.rule_id,
            "rule_version": req.rule_version,
            "revoked_count": revoked_count,
        },
    )
    return {
        "rule_id": req.rule_id,
        "rule_version": req.rule_version,
        "revoked_count": revoked_count,
    }


def execute_replay_quarantine(
    session: Session,
    viewer: ViewerContext,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    _require_instance_dir(config_dir)
    summary = replay_quarantine(session, viewer.tenant_id, on_frozen="disclose")
    log_event(
        session,
        viewer.tenant_id,
        "cockpit_replay_quarantine",
        actor=viewer.user_id,
        payload={
            "resolved_count": summary.resolved_count,
            "still_pending_count": summary.still_pending_count,
            "disclosure_count": len(summary.disclosures),
        },
    )
    return {
        "resolved_count": summary.resolved_count,
        "still_pending_count": summary.still_pending_count,
        "disclosures": [asdict(d) for d in summary.disclosures],
    }


def _previous_period(start_s: str, end_s: str) -> tuple[str, str]:
    sd = date.fromisoformat(start_s)
    ed = date.fromisoformat(end_s)
    if sd.day == 1 and ed.day == 1:
        # 自然月回推上月
        prev_end = sd
        prev_start = (sd - timedelta(days=1)).replace(day=1)
        return prev_start.isoformat(), prev_end.isoformat()
    span = max(1, (ed - sd).days)
    return (sd - timedelta(days=span)).isoformat(), sd.isoformat()


def query_attribution(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    *,
    current_start: str | None = None,
    current_end: str | None = None,
    baseline_start: str | None = None,
    baseline_end: str | None = None,
) -> dict[str, Any]:
    cs = current_start or filters.period_start
    ce = current_end or filters.period_end
    if baseline_start and baseline_end:
        bs, be = baseline_start, baseline_end
    else:
        bs, be = _previous_period(cs, ce)

    if filters.as_of_date:
        ceiling_end = (date.fromisoformat(filters.as_of_date) + timedelta(days=1)).isoformat()
        if ce > ceiling_end:
            ce = ceiling_end
        if be > ceiling_end:
            be = ceiling_end
    if cs >= ce:
        raise ValueError("current 有效统计区间为空或超过当前截数日")
    if bs >= be:
        raise ValueError("baseline 有效统计区间为空或超过当前截数日")
    if be > cs:
        raise ValueError("baseline 期间必须早于且不与 current 期间重叠")

    res = fact_attribution(
        session,
        viewer.tenant_id,
        (cs, ce),
        (bs, be),
        sku=filters.sku,
        category=filters.category,
        store_key=filters.store_key,
        dimension_as_of=filters.dimension_as_of,
        as_of_date=filters.as_of_date,
        dim_key=filters.dim_key,
        dim_node_code=filters.dim_node,
    )
    store_name: str | None = None
    scope_order_links: list[dict[str, str]] = []
    if filters.store_key:
        raw_sname = session.scalar(
            text(
                "SELECT MIN(v.name) FROM v_canonical_customers v"
                " WHERE v.tenant_id = :t AND v.canonical_key = :skey"
            ),
            {"t": viewer.tenant_id, "skey": filters.store_key},
        )
        store_name = str(raw_sname).strip() if raw_sname else None
        order_rows = session.execute(
            text(
                """
                SELECT o.doc_no, MAX(o.business_date) AS max_bdate
                  FROM std_sales_orders o
                  JOIN std_sales_order_lines l ON l.order_id = o.order_id
                  JOIN std_products p ON p.product_id = l.product_id
                 WHERE o.tenant_id = :t
                   AND o.order_status IN ('confirmed', 'header_only')
                   AND (
                       (
                           o.business_date >= CAST(:bs AS date)
                           AND o.business_date < CAST(:be AS date)
                       )
                       OR (
                           o.business_date >= CAST(:cs AS date)
                           AND o.business_date < CAST(:ce AS date)
                       )
                   )
                   AND o.business_date <= CAST(:as_of AS date)
                   AND COALESCE(o.delivery_store_id, o.billing_customer_id) IN (
                       SELECT vc.customer_id FROM v_canonical_customers vc
                        WHERE vc.tenant_id = :t AND vc.canonical_key = :skey
                   )
                   AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                   AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                 GROUP BY o.doc_no
                 ORDER BY max_bdate DESC, o.doc_no DESC
                 LIMIT 4
                """
            ),
            {
                "t": viewer.tenant_id,
                "bs": bs,
                "be": be,
                "cs": cs,
                "ce": ce,
                "as_of": filters.as_of_date or ce,
                "skey": filters.store_key,
                "sku": filters.sku,
                "cat": filters.category,
            },
        ).all()
        scope_order_links = [
            {
                "doc_no": str(doc_no),
                "detail_url": make_detail_issuer_url(
                    f"sales_order:{doc_no}", is_demo=viewer.is_demo
                ),
            }
            for doc_no, _max_bdate in order_rows
        ]
    facts_out: list[dict[str, Any]] = []
    for vf in res.verified_facts:
        order_links = [
            {
                "doc_no": doc_no,
                "detail_url": make_detail_issuer_url(
                    f"sales_order:{doc_no}", is_demo=viewer.is_demo
                ),
            }
            for doc_no in vf.get("order_docs", [])
        ]
        facts_out.append({**vf, "order_links": order_links})

    disc_out = (
        _disclosure_out(res.disclosure, viewer).model_dump() if res.disclosure is not None else None
    )
    return {
        "current_period": list(res.current_period),
        "baseline_period": list(res.baseline_period),
        "sku": res.sku,
        "store_key": filters.store_key,
        "store_name": store_name,
        "scope_order_links": scope_order_links,
        "current_cents": res.current_cents,
        "baseline_cents": res.baseline_cents,
        "delta_cents": res.delta_cents,
        "change_pct": res.change_pct,
        "threshold_pct": res.threshold_pct,
        "conclusion": res.conclusion.value,
        "verified_facts": facts_out,
        "unverified_causes": res.unverified_causes,
        "summary_text": res.summary_text,
        "disclosure": disc_out,
    }
