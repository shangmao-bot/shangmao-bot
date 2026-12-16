"""商品级 CompanyFact 关联与波动归因闭环（WO-25）。

硬规则（V0.2 §四.3 #5）：
- kb_fact_product_tags 随父表 kb_company_customer_facts 做 RLS 片区隔离；
- 变动归因严格在调用者 rls_session 内计算；
- 显式拆开 verified_facts（带原单与客户/商品证据）与 unverified_causes（待核原因）；
- 复用 meeting_fsm.Conclusion 语义：无已确认事实依据时返回 INSUFFICIENT_EVIDENCE，绝不瞎编原因；
- 摘要文本可过 verifier.verify_text 裸数字校验与 DataEgressGuard 出网脱敏。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ontology.concepts import (
    Disclosure,
    _get_concept_params,
    _same_session_disclosure,
    period_label,
)
from shangmao.ontology.primitives import customer_dim_join_sql, run_primitive
from shangmao.orchestrator.meeting_fsm import Conclusion


@dataclass
class AttributionResult:
    current_period: tuple[str, str]
    baseline_period: tuple[str, str]
    sku: str | None
    current_cents: int | None
    baseline_cents: int | None
    delta_cents: int | None
    change_pct: float | None
    threshold_pct: float
    conclusion: Conclusion
    verified_facts: list[dict[str, Any]] = field(default_factory=list)
    unverified_causes: list[str] = field(default_factory=list)
    summary_text: str = ""
    disclosure: Disclosure | None = None
    store_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        cur_last = (date.fromisoformat(self.current_period[1]) - timedelta(days=1)).isoformat()
        base_last = (date.fromisoformat(self.baseline_period[1]) - timedelta(days=1)).isoformat()
        return {
            "current_period": list(self.current_period),
            "baseline_period": list(self.baseline_period),
            "current_end_inclusive": cur_last,
            "baseline_end_inclusive": base_last,
            "sku": self.sku,
            "store_key": self.store_key,
            "current_cents": self.current_cents,
            "baseline_cents": self.baseline_cents,
            "delta_cents": self.delta_cents,
            "change_pct": self.change_pct,
            "threshold_pct": self.threshold_pct,
            "conclusion": self.conclusion.value,
            "verified_facts": self.verified_facts,
            "unverified_causes": self.unverified_causes,
            "summary_text": self.summary_text,
            "disclosure": (
                {
                    "cutoff_at": self.disclosure.cutoff_at,
                    "caliber_note": self.disclosure.caliber_note,
                    "note": self.disclosure.note,
                }
                if self.disclosure
                else None
            ),
        }


def tag_fact_products(
    session: Session,
    tenant_id: str,
    fact_id: int,
    canonical_skus: list[str],
) -> int:
    """为已确认的公司客户事实打上商品标签，供商品级归因检索。"""
    inserted = 0
    for sku in canonical_skus:
        clean = sku.strip()
        if not clean:
            continue
        res = session.execute(
            text(
                "INSERT INTO kb_fact_product_tags (tenant_id, fact_id, canonical_sku)"
                " VALUES (:t, :f, :sku)"
                " ON CONFLICT (tenant_id, fact_id, canonical_sku) DO NOTHING"
                " RETURNING fact_id"
            ),
            {"t": tenant_id, "f": fact_id, "sku": clean},
        ).scalar()
        if res is not None:
            inserted += 1
    return inserted


def fact_attribution(
    session: Session,
    tenant_id: str,
    current_period: tuple[str, str],
    baseline_period: tuple[str, str],
    *,
    sku: str | None = None,
    category: str | None = None,
    store_key: str | None = None,
    dimension_as_of: Literal["event_date", "current"] = "event_date",
    as_of_date: str | None = None,
    dim_key: str | None = None,
    dim_node_code: str | None = None,
) -> AttributionResult:
    """结合经营变动与已核现场事实产出三态归因结论（同会话 RLS + 无瞎猜）。"""
    eff_cs, eff_ce = current_period
    eff_bs, eff_be = baseline_period
    if as_of_date:
        ceil_end = (date.fromisoformat(as_of_date) + timedelta(days=1)).isoformat()
        if eff_ce > ceil_end:
            eff_ce = ceil_end
        if eff_be > ceil_end:
            eff_be = ceil_end
    current_period = (eff_cs, eff_ce)
    baseline_period = (eff_bs, eff_be)
    cur_res = run_primitive(
        session,
        tenant_id,
        "net_sales_cents",
        period=current_period,
        group_by_dim=dim_key,
        filter_dim_node=dim_node_code,
        entity_filter=sku,
        product_category=category,
        store_key=store_key,
        dimension_as_of=dimension_as_of,
        as_of_date=as_of_date,
    )
    base_res = run_primitive(
        session,
        tenant_id,
        "net_sales_cents",
        period=baseline_period,
        group_by_dim=dim_key,
        filter_dim_node=dim_node_code,
        entity_filter=sku,
        product_category=category,
        store_key=store_key,
        dimension_as_of=dimension_as_of,
        as_of_date=as_of_date,
    )
    cur_cov = cur_res.extra_metrics.get("return_coverage") or {"complete": True}
    base_cov = base_res.extra_metrics.get("return_coverage") or {"complete": True}
    cur_cents: int | None = int(cur_res.total) if cur_res.total is not None else None
    base_cents: int | None = int(base_res.total) if base_res.total is not None else None
    delta_cents: int | None = (
        cur_cents - base_cents
        if (
            cur_cents is not None
            and base_cents is not None
            and cur_cov.get("comparable", True)
            and base_cov.get("comparable", True)
        )
        else None
    )
    change_pct: float | None = (
        round((delta_cents / base_cents) * 100.0, 2)
        if (delta_cents is not None and base_cents is not None and base_cents > 0)
        else None
    )
    params = _get_concept_params(session, tenant_id, "fact_attribution")
    threshold_pct = float(params.get("drop_threshold_pct", 15))

    fact_date = "(COALESCE(m.confirmed_at, f.created_at) AT TIME ZONE 'Asia/Shanghai')::date"
    dim_join = ""
    if dim_key and dim_node_code:
        dim_join = customer_dim_join_sql(
            fact_date if dimension_as_of == "event_date" else "CAST(:as_of AS date)",
            "f.customer_id",
            join_kind="JOIN",
            node_code_param=":node",
        )
    evidence_scope = {
        "t": tenant_id,
        "sku": sku,
        "category": category,
        "skey": store_key,
        "dk": dim_key,
        "node": dim_node_code,
        "as_of": as_of_date or current_period[1],
        "ps": current_period[0],
        "pe": current_period[1],
    }
    fact_rows = (
        session.execute(
            text(
                f"""
                SELECT DISTINCT f.fact_id, f.customer_id, c.name AS customer_name,
                       f.fact_text, f.fact_kind,
                       m.matter_id
                FROM kb_company_customer_facts f
                JOIN std_customers c ON c.customer_id = f.customer_id
                JOIN kb_customer_matters m ON m.matter_id = f.source_matter_id
                LEFT JOIN kb_fact_product_tags t
                  ON t.tenant_id = f.tenant_id AND t.fact_id = f.fact_id
                LEFT JOIN std_products p ON p.tenant_id = f.tenant_id AND p.sku = t.canonical_sku
                {dim_join}
                WHERE f.tenant_id = :t AND m.status = 'confirmed'
                  AND {fact_date} >= CAST(:ps AS date) AND {fact_date} < CAST(:pe AS date)
                  AND {fact_date} <= CAST(:as_of AS date)
                  AND (CAST(:category AS text) IS NULL OR p.base_category = :category)
                  AND (CAST(:sku AS text) IS NULL OR t.canonical_sku = CAST(:sku AS text))
                  AND (
                      CAST(:skey AS text) IS NULL
                      OR f.customer_id IN (
                          SELECT vc.customer_id FROM v_canonical_customers vc
                          WHERE vc.tenant_id = :t AND vc.canonical_key = CAST(:skey AS text)
                      )
                  )
                ORDER BY f.fact_id DESC
                LIMIT 20
                """
            ),
            evidence_scope,
        )
        .mappings()
        .all()
    )

    verified_facts: list[dict[str, Any]] = []
    for fr in fact_rows:
        fid = int(fr["fact_id"])
        mid = int(fr["matter_id"])
        skus = session.scalars(
            text(
                "SELECT canonical_sku FROM kb_fact_product_tags"
                " WHERE tenant_id = :t AND fact_id = :f ORDER BY canonical_sku"
            ),
            {"t": tenant_id, "f": fid},
        ).all()
        order_docs = session.scalars(
            text(
                "SELECT DISTINCT o.doc_no FROM kb_matter_order_links k"
                " JOIN std_sales_order_lines l ON l.line_id = k.erp_order_line_id"
                " JOIN std_sales_orders o ON o.order_id = l.order_id"
                " JOIN std_products p ON p.product_id = l.product_id"
                " WHERE k.tenant_id = :t AND k.matter_id = :m"
                "   AND o.business_date >= CAST(:ps AS date)"
                "   AND o.business_date < CAST(:pe AS date)"
                "   AND o.business_date <= CAST(:as_of AS date)"
                "   AND o.order_status = 'confirmed'"
                "   AND ("
                "       CASE WHEN CAST(:skey AS text) IS NOT NULL THEN"
                "           COALESCE(o.delivery_store_id, o.billing_customer_id) IN ("
                "               SELECT vc.customer_id FROM v_canonical_customers vc"
                "               WHERE vc.tenant_id = :t"
                "                 AND vc.canonical_key = CAST(:skey AS text)"
                "           )"
                "       ELSE COALESCE(o.delivery_store_id, o.billing_customer_id) = :cid END"
                "   )"
                "   AND (CAST(:sku AS text) IS NULL OR p.sku = :sku)"
                "   AND (CAST(:category AS text) IS NULL OR p.base_category = :category)"
                "   AND k.link_status = 'confirmed_by_ref'"
                " ORDER BY o.doc_no"
            ),
            {**evidence_scope, "m": mid, "cid": fr["customer_id"]},
        ).all()
        verified_facts.append(
            {
                "fact_id": fid,
                "customer_name": str(fr["customer_name"]),
                "fact_text": str(fr["fact_text"]),
                "fact_kind": str(fr["fact_kind"]),
                "skus": [str(s) for s in skus],
                "order_docs": [str(d) for d in order_docs],
            }
        )

    store_label: str | None = None
    if store_key:
        raw_sname = session.scalar(
            text(
                "SELECT MIN(v.name) FROM v_canonical_customers v"
                " WHERE v.tenant_id = :t AND v.canonical_key = CAST(:skey AS text)"
            ),
            {"t": tenant_id, "skey": store_key},
        )
        store_label = str(raw_sname).strip() if raw_sname else store_key

    cur_span = period_label(current_period[0], current_period[1])
    base_span = period_label(baseline_period[0], baseline_period[1])
    scope_tags: list[str] = []
    if store_label:
        scope_tags.append(f"门店 {store_label}")
    if sku:
        scope_tags.append(f"商品 {sku}")
    elif category:
        scope_tags.append(f"品类 {category}")
    scope_suffix = f"（{' · '.join(scope_tags)}）" if scope_tags else ""

    unverified_causes: list[str] = []
    disc = _same_session_disclosure(
        session,
        tenant_id,
        caliber_note=f"波动归因对比：本期 {cur_span} vs 基期 {base_span}{scope_suffix}",
        dim_key=dim_key,
    )
    if not cur_cov["complete"] and cur_cov.get("note"):
        unverified_causes.append(f"本期{cur_cov['note']}")
    if not base_cov["complete"] and base_cov.get("note"):
        unverified_causes.append(f"基期{base_cov['note']}")
    if disc.note:
        unverified_causes.append(disc.note)

    if store_label and sku:
        target_label = f"门店「{store_label}」商品 {sku}"
    elif store_label and category:
        target_label = f"门店「{store_label}」品类 {category}"
    elif store_label:
        target_label = f"门店「{store_label}」"
    elif sku:
        target_label = f"商品 {sku}"
    elif category:
        target_label = f"品类 {category}"
    else:
        target_label = "经营范围"
    if cur_cents is None or base_cents is None or delta_cents is None:
        conclusion = Conclusion.INSUFFICIENT_EVIDENCE
        unverified_causes.append("本期或基期采集覆盖不足，不能将待核金额归零或计算同比环比")
        cur_txt = f"{cur_cents / 100:.2f} 元" if cur_cents is not None else "待核（覆盖不足）"
        base_txt = f"{base_cents / 100:.2f} 元" if base_cents is not None else "待核（覆盖不足）"
        summary_text = (
            f"{target_label}在 {cur_span} 净销售 {cur_txt}，"
            f"基期 {base_span} 净销售 {base_txt}，"
            f"变动待核（严守 NULL ≠ 0，禁止计算环比）；"
            f"已核现场事实 {len(verified_facts)} 条，变动原因待核。"
        )
    else:
        if not verified_facts:
            conclusion = Conclusion.INSUFFICIENT_EVIDENCE
            unverified_causes.append("尚无已确认的客户或商品现场事实依据，证据不足以归因")
        else:
            conclusion = Conclusion.PENDING_DECISION
            unverified_causes.append("竞品促销、天气与未录入拜访等外部变量仍待现场复核")

        # 摘要文本全部使用工具返回值，确保直接通过 verifier.verify_text
        summary_text = (
            f"{target_label}在 {cur_span} 净销售 "
            f"{cur_cents / 100:.2f} 元，基期 {base_span} "
            f"净销售 {base_cents / 100:.2f} 元，变动 {delta_cents / 100:.2f} 元；"
            f"已核现场事实 {len(verified_facts)} 条，变动原因待核。"
        )

    return AttributionResult(
        current_period=current_period,
        baseline_period=baseline_period,
        sku=sku,
        store_key=store_key,
        current_cents=cur_cents,
        baseline_cents=base_cents,
        delta_cents=delta_cents,
        change_pct=change_pct,
        threshold_pct=threshold_pct,
        conclusion=conclusion,
        verified_facts=verified_facts,
        unverified_causes=unverified_causes,
        summary_text=summary_text,
        disclosure=disc,
    )
