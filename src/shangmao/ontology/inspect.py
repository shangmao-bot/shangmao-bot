"""本体覆盖度自省（smb ontology inspect）。

严格遵守安全红线：
- inspect 输出全公司范围的数据覆盖度与挂起金额，仅限管理岗（smb_staff）调用，
  业务员（sales）一律拒访（PermissionError）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.db.session import STAFF_ROLES
from shangmao.ontology.registry import CoreOntology, RequiresSpec, load_core_ontology


@dataclass
class CapabilityStatus:
    key: str
    title: str
    status: str  # ready / partial / locked
    missing_tables: list[str] = field(default_factory=list)
    missing_dimensions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class InspectReport:
    tenant_id: str
    table_counts: dict[str, int]
    history_days: int
    date_range: tuple[str | None, str | None]
    quarantine_pending_rows: int
    quarantine_pending_amount_cents: int | None
    missing_cost_skus: int
    missing_expiry_snapshots: int
    ontology_counts: dict[str, int]
    dimensions: list[str]
    concepts: list[CapabilityStatus]
    scenarios: list[CapabilityStatus]
    next_actions: list[str]
    quarantine_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "table_counts": self.table_counts,
            "history_days": self.history_days,
            "date_range": list(self.date_range),
            "quarantine_pending_rows": self.quarantine_pending_rows,
            "quarantine_pending_amount_cents": self.quarantine_pending_amount_cents,
            "quarantine_samples": self.quarantine_samples,
            "missing_cost_skus": self.missing_cost_skus,
            "missing_expiry_snapshots": self.missing_expiry_snapshots,
            "ontology_counts": self.ontology_counts,
            "dimensions": self.dimensions,
            "concepts": [
                {
                    "key": c.key,
                    "title": c.title,
                    "status": c.status,
                    "missing_tables": c.missing_tables,
                    "missing_dimensions": c.missing_dimensions,
                    "notes": c.notes,
                }
                for c in self.concepts
            ],
            "scenarios": [
                {
                    "key": s.key,
                    "title": s.title,
                    "status": s.status,
                    "missing_tables": s.missing_tables,
                    "missing_dimensions": s.missing_dimensions,
                    "notes": s.notes,
                }
                for s in self.scenarios
            ],
            "next_actions": self.next_actions,
        }


def _eval_requires(
    key: str,
    title: str,
    req: RequiresSpec,
    table_counts: dict[str, int],
    dim_binding_counts: dict[str, int],
    history_days: int,
    quarantine_rows: int,
) -> CapabilityStatus:
    missing_tables = [t for t in req.tables if table_counts.get(t, 0) == 0]
    missing_dims = [d for d in req.dimensions if dim_binding_counts.get(d, 0) == 0]
    notes: list[str] = []
    if missing_tables or missing_dims:
        return CapabilityStatus(key, title, "locked", missing_tables, missing_dims, notes)
    status = "ready"
    if req.min_history_days > 0 and history_days < req.min_history_days:
        status = "partial"
        notes.append(f"历史天数为 {history_days} 天，建议 >= {req.min_history_days} 天")
    if quarantine_rows > 0:
        status = "partial"
        notes.append(f"待归属挂起区尚有 {quarantine_rows} 行")
    for opt_dim in req.optional_dimensions:
        if dim_binding_counts.get(opt_dim, 0) == 0:
            notes.append(f"可选维度 {opt_dim} 尚未绑定，可按全量口径查看")
    return CapabilityStatus(key, title, status, missing_tables, missing_dims, notes)


def inspect_ontology(
    session: Session,
    tenant_id: str,
    *,
    role: str,
    core: CoreOntology | None = None,
) -> InspectReport:
    """检查当前租户的数据覆盖度、挂起断点与可点亮概念/场景。"""
    if role not in STAFF_ROLES:
        raise PermissionError("inspect 涉及全公司数据覆盖度与待核金额，仅限管理岗调用")

    ont = core or load_core_ontology()
    tracked_tables = sorted(
        {
            *(spec.table for spec in ont.objects.values()),
            "std_sales_order_lines",
            "std_delivery_lines",
            "std_return_lines",
            "std_stock_count_lines",
            "std_settlement_lines",
            "fin_fee_ledger",
            "kb_fact_product_tags",
        }
    )
    table_counts: dict[str, int] = {}
    for tbl in tracked_tables:
        cnt = session.scalar(
            text(f"SELECT COUNT(*) FROM {tbl} WHERE tenant_id = :t"), {"t": tenant_id}
        )
        table_counts[tbl] = int(cnt or 0)

    span = session.execute(
        text(
            "SELECT MIN(business_date)::text, MAX(business_date)::text,"
            "       COALESCE((MAX(business_date) - MIN(business_date)) + 1, 0)"
            " FROM std_sales_orders WHERE tenant_id = :t"
        ),
        {"t": tenant_id},
    ).one()
    date_range = (span[0], span[1])
    history_days = int(span[2] or 0)

    q_row = session.execute(
        text(
            "SELECT COUNT(*), SUM(affected_amount_cents)"
            " FROM ingest_quarantine_rows WHERE tenant_id = :t AND status = 'pending'"
        ),
        {"t": tenant_id},
    ).one()
    q_count = int(q_row[0] or 0)
    q_cents: int | None = 0 if q_count == 0 else (int(q_row[1]) if q_row[1] is not None else None)
    q_samples: list[dict[str, Any]] = []
    if q_count > 0:
        sample_rows = (
            session.execute(
                text(
                    "SELECT quarantine_id, table_name, natural_doc_key, reason_code,"
                    "       affected_amount_cents,"
                    "       raw_payload->>'doc_no' AS doc_no,"
                    "       COALESCE(raw_payload->>'source_sku', raw_payload->>'sku') AS source_sku"
                    " FROM ingest_quarantine_rows"
                    " WHERE tenant_id = :t AND status = 'pending'"
                    " ORDER BY quarantine_id LIMIT 5"
                ),
                {"t": tenant_id},
            )
            .mappings()
            .all()
        )
        q_samples = [
            {
                "quarantine_id": int(sr["quarantine_id"]),
                "table_name": str(sr["table_name"]),
                "natural_doc_key": str(sr["natural_doc_key"]),
                "reason_code": str(sr["reason_code"]),
                "affected_amount_cents": (
                    int(sr["affected_amount_cents"])
                    if sr["affected_amount_cents"] is not None
                    else None
                ),
                "doc_no": str(sr["doc_no"]) if sr["doc_no"] else None,
                "source_sku": str(sr["source_sku"]) if sr["source_sku"] else None,
            }
            for sr in sample_rows
        ]

    missing_cost = int(
        session.scalar(
            text(
                "SELECT COUNT(*) FROM std_products"
                " WHERE tenant_id = :t AND unit_cost_cents IS NULL"
            ),
            {"t": tenant_id},
        )
        or 0
    )
    missing_expiry = int(
        session.scalar(
            text(
                "SELECT COUNT(*) FROM std_inventory_snapshots"
                " WHERE tenant_id = :t AND expiry_date IS NULL"
            ),
            {"t": tenant_id},
        )
        or 0
    )

    ont_tables = (
        "ont_parties",
        "ont_canonical_merges",
        "ont_product_packs",
        "ont_product_source_maps",
        "ont_entity_aliases",
        "ont_dimensions",
        "ont_entity_dimension_bindings",
        "ont_entity_attributes",
        "ont_concept_params",
        "ont_enabled_scenarios",
        "ont_link_rules",
        "ont_fulfillment_links",
        "ont_settlement_links",
        "ont_fee_links",
        "ont_receipt_links",
        "ont_party_links",
        "ont_external_id_links",
    )
    ont_counts = {
        tbl: int(
            session.scalar(
                text(f"SELECT COUNT(*) FROM {tbl} WHERE tenant_id = :t"), {"t": tenant_id}
            )
            or 0
        )
        for tbl in ont_tables
    }

    dim_rows = session.execute(
        text(
            "SELECT d.dim_key, COUNT(b.binding_key)"
            " FROM ont_dimensions d"
            " LEFT JOIN ont_entity_dimension_bindings b"
            "   ON b.tenant_id = d.tenant_id AND b.dim_key = d.dim_key"
            " WHERE d.tenant_id = :t"
            " GROUP BY d.dim_key ORDER BY d.dim_key"
        ),
        {"t": tenant_id},
    ).all()
    dim_binding_counts = {str(r[0]): int(r[1] or 0) for r in dim_rows}

    concepts = [
        _eval_requires(
            k, spec.title, spec.requires, table_counts, dim_binding_counts, history_days, q_count
        )
        for k, spec in ont.concepts.items()
    ]
    scenarios = [
        _eval_requires(
            k, spec.title, spec.requires, table_counts, dim_binding_counts, history_days, q_count
        )
        for k, spec in ont.scenarios.items()
    ]

    next_actions: list[str] = []
    if q_count > 0:
        q_amt_str = f"涉及 {q_cents / 100:.2f} 元" if q_cents is not None else "涉及金额待核"
        next_actions.append(
            f"待归属挂起区有 {q_count} 行（{q_amt_str}），"
            "确认货号/客户后执行 smb ontology replay-quarantine"
        )
    if dim_binding_counts.get("route", 0) == 0 and table_counts.get("std_customers", 0) > 0:
        next_actions.append("导入客户线路表：smb ontology import dimensions <客户线路.xlsx|csv>")
    if ont_counts["ont_product_packs"] == 0 and table_counts.get("std_products", 0) > 0:
        next_actions.append("导入商品箱规表：smb ontology import packs <商品箱规.xlsx|csv>")
    unlinked_settle = int(
        session.scalar(
            text(
                "SELECT COUNT(*) FROM std_settlement_lines sl"
                " JOIN std_settlements s ON s.tenant_id = sl.tenant_id AND s.doc_no = sl.doc_no"
                " WHERE sl.tenant_id = :t"
                "   AND NOT EXISTS ("
                "       SELECT 1 FROM ont_settlement_links ol"
                "       WHERE ol.tenant_id = sl.tenant_id"
                "         AND ol.from_line_key = ("
                "             'line:settlement:' || s.source_system || ':' || sl.doc_no"
                "             || ':' || sl.line_no"
                "         )"
                "         AND ol.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
                "   )"
            ),
            {"t": tenant_id},
        )
        or 0
    )
    if unlinked_settle > 0:
        next_actions.append(
            f"发现 {unlinked_settle} 条未关联合同单据的结算行，"
            "可执行 smb ontology discover --focus links"
        )
    if not next_actions and table_counts.get("std_sales_orders", 0) == 0:
        next_actions.append("先导入销售、库存与客户三张基础表：smb import <目录> --tenant <租户>")

    return InspectReport(
        tenant_id=tenant_id,
        table_counts=table_counts,
        history_days=history_days,
        date_range=date_range,
        quarantine_pending_rows=q_count,
        quarantine_pending_amount_cents=q_cents,
        missing_cost_skus=missing_cost,
        missing_expiry_snapshots=missing_expiry,
        ontology_counts=ont_counts,
        dimensions=sorted(dim_binding_counts),
        concepts=concepts,
        scenarios=scenarios,
        next_actions=next_actions[:3],
        quarantine_samples=q_samples,
    )
