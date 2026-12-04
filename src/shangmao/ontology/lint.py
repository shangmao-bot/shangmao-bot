"""本体一致性与安全红线巡检（smb ontology lint）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.db.session import STAFF_ROLES
from shangmao.ingest.source_reader import load_mapping
from shangmao.ontology.pack_resolver import check_catalog_conflicts


@dataclass
class LintReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def lint_ontology(
    session: Session,
    tenant_id: str,
    *,
    role: str,
    mapping_paths: list[Path] | None = None,
    source_system: str = "default",
) -> LintReport:
    """检查维度环、区间重叠、GTIN 冲突、旧 catalog 冲突、挂起区及数据库安全基线。"""
    if role not in STAFF_ROLES:
        raise PermissionError("lint 涉及全公司本体审计，仅限管理岗调用")

    report = LintReport()

    # 1. 安全红线检查：零物化视图 + v_* 视图强制 security_invoker=true
    matviews = session.execute(
        text("SELECT matviewname FROM pg_matviews WHERE schemaname = 'public'")
    ).scalars().all()
    if matviews:
        report.errors.append(f"违反安全红线：存在物化视图 {list(matviews)}")

    views = session.execute(
        text(
            "SELECT c.relname, c.reloptions FROM pg_class c"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = 'public' AND c.relkind = 'v' AND c.relname LIKE 'v_%'"
        )
    ).all()
    for vname, opts in views:
        if not opts or "security_invoker=true" not in opts:
            report.errors.append(f"视图 {vname} 未启用 security_invoker=true")

    # 2. 维度节点循环引用与断链检查
    nodes = session.execute(
        text(
            "SELECT node_key, parent_node_key FROM ont_dimension_nodes WHERE tenant_id = :t"
        ),
        {"t": tenant_id},
    ).all()
    parent_map = {str(n[0]): (str(n[1]) if n[1] else None) for n in nodes}
    for nk in parent_map:
        seen = {nk}
        cur = parent_map[nk]
        while cur is not None:
            if cur not in parent_map:
                report.errors.append(f"维度节点 {nk} 引用了不存在的上级 {cur}")
                break
            if cur in seen:
                report.errors.append(f"维度节点存在循环引用: {cur}")
                break
            seen.add(cur)
            cur = parent_map[cur]

    # 3. 来源货号有效区间重叠检查
    overlaps = session.execute(
        text(
            "SELECT a.map_key, b.map_key FROM ont_product_source_maps a"
            " JOIN ont_product_source_maps b"
            "   ON a.tenant_id = b.tenant_id"
            "  AND a.source_system = b.source_system"
            "  AND a.source_sku = b.source_sku"
            "  AND a.source_unit = b.source_unit"
            "  AND a.map_key < b.map_key"
            " WHERE a.tenant_id = :t AND a.status = 'confirmed' AND b.status = 'confirmed'"
            "   AND (a.valid_to IS NULL OR a.valid_to >= b.valid_from)"
            "   AND (b.valid_to IS NULL OR a.valid_from <= b.valid_to)"
        ),
        {"t": tenant_id},
    ).all()
    for mk1, mk2 in overlaps:
        report.errors.append(f"来源货号映射有效区间重叠: {mk1} 与 {mk2}")

    # 4. 有效 GTIN 跨包装冲突检查
    gtin_conflicts = session.execute(
        text(
            "SELECT a.gtin, a.pack_key, b.pack_key FROM ont_product_packs a"
            " JOIN ont_product_packs b"
            "   ON a.tenant_id = b.tenant_id AND a.gtin = b.gtin AND a.pack_key < b.pack_key"
            " WHERE a.tenant_id = :t AND a.status = 'confirmed' AND b.status = 'confirmed'"
            "   AND a.gtin IS NOT NULL AND a.gtin <> ''"
            "   AND (a.valid_to IS NULL OR a.valid_to >= b.valid_from)"
            "   AND (b.valid_to IS NULL OR a.valid_from <= b.valid_to)"
            "   AND (a.canonical_sku <> b.canonical_sku OR a.base_unit <> b.base_unit"
            "        OR a.units_per_trade <> b.units_per_trade)"
        ),
        {"t": tenant_id},
    ).all()
    for gtin, pk1, pk2 in gtin_conflicts:
        report.errors.append(f"条码 {gtin} 在 {pk1} 与 {pk2} 间存在箱规冲突")

    # 5. 旧 catalog 与本体投影冲突检查
    for mpath in mapping_paths or []:
        if mpath.is_file():
            mapping = load_mapping(mpath)
            if mapping.catalog:
                conflicts = check_catalog_conflicts(
                    session, tenant_id, source_system, mapping.catalog
                )
                report.errors.extend(conflicts)
                if not conflicts:
                    report.warnings.append(
                        f"{mpath.name} 仍保留旧 catalog，"
                        "建议执行 smb ontology migrate-catalog 迁入事件日志"
                    )

    # 6. 孤儿绑定与待处理挂起警告
    orphan_dims = session.scalar(
        text(
            "SELECT COUNT(*) FROM ont_entity_dimension_bindings b"
            " WHERE b.tenant_id = :t AND b.entity_type = 'customer'"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM v_canonical_customers v"
            "       WHERE v.tenant_id = b.tenant_id"
            "         AND (v.natural_key = b.entity_key OR v.canonical_key = b.entity_key)"
            "   )"
        ),
        {"t": tenant_id},
    )
    if orphan_dims:
        report.warnings.append(f"存在 {int(orphan_dims)} 条暂未匹配到本地客户档的维度绑定")

    pending_q = session.scalar(
        text(
            "SELECT COUNT(*) FROM ingest_quarantine_rows"
            " WHERE tenant_id = :t AND status = 'pending'"
        ),
        {"t": tenant_id},
    )
    if pending_q:
        report.warnings.append(f"待归属挂起区尚有 {int(pending_q)} 行未解挂")

    # 7. 唯一载体视图冲突检查（coalesce_view 若原外键与关系表指向不同目标则报错）
    for view_name, label in (
        ("v_link_fulfillment", "履约关系"),
        ("v_link_fee_attribution", "费用归属"),
        ("v_link_receipt_allocation", "回单分摊"),
    ):
        conflict_cnt = int(
            session.scalar(
                text(f"SELECT COUNT(*) FROM {view_name} WHERE tenant_id = :t AND has_conflict"),
                {"t": tenant_id},
            )
            or 0
        )
        if conflict_cnt:
            report.errors.append(
                f"{label}唯一载体视图 {view_name} 存在 {conflict_cnt} 条外键与关系表冲突"
            )

    # 8. 银行回单分摊合计数校验（一笔拆核多单时，各分摊行之和必须等于回单总额）
    alloc_mismatches = session.execute(
        text(
            "SELECT rl.receipt_doc_no, b.amount_cents, SUM(rl.allocated_cents) AS sum_alloc"
            " FROM ont_receipt_links rl"
            " JOIN std_bank_receipts b"
            "   ON b.tenant_id = rl.tenant_id AND b.doc_no = rl.receipt_doc_no"
            " WHERE rl.tenant_id = :t"
            "   AND rl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            " GROUP BY rl.receipt_doc_no, b.amount_cents"
            " HAVING SUM(rl.allocated_cents) <> b.amount_cents"
        ),
        {"t": tenant_id},
    ).all()
    for rdoc, ramt, s_alloc in alloc_mismatches:
        report.errors.append(
            f"回单 {rdoc} 总额 {int(ramt)} 分与拆核合计 {int(s_alloc)} 分不平"
        )

    # 9. PG 事务单轨事件链完整性检核（零空洞、哈希连贯）
    from shangmao.ontology.event_store import verify_event_chain

    chain_ok, chain_errors = verify_event_chain(session, tenant_id)
    if not chain_ok:
        report.errors.extend(chain_errors)

    # 10. 价值判断库 source_ref 悬挂引用检核（指向不存在或已撤销/过期/退役的本体事件时报错）
    ref_rows = session.execute(
        text(
            "SELECT rule_code, source_ref"
            " FROM kb_company_judgment_rules"
            " WHERE tenant_id = :t"
            "   AND status = 'active'"
            "   AND source_ref LIKE 'ont_event:%'"
        ),
        {"t": tenant_id},
    ).all()
    for rule_code, source_ref in ref_rows:
        ev_id = str(source_ref).split("ont_event:", 1)[1].strip()
        if not ev_id:
            report.errors.append(f"判断规则 {rule_code} 的 source_ref 为空事件引用: {source_ref}")
            continue
        ev_row = session.execute(
            text(
                "SELECT event_type, payload FROM ont_events"
                " WHERE tenant_id = :t AND event_id = :eid"
            ),
            {"t": tenant_id, "eid": ev_id},
        ).first()
        if ev_row is None:
            report.errors.append(
                f"判断规则 {rule_code} 引用了不存在的本体事件 {source_ref}（悬挂引用）"
            )
            continue
        ev_type = str(ev_row[0])
        if ev_type == "UPSERT_PROCESS_EXCEPTION":
            exc_status = session.scalar(
                text(
                    "SELECT status FROM ont_process_exceptions"
                    " WHERE tenant_id = :t AND source_event_id = :eid"
                ),
                {"t": tenant_id, "eid": ev_id},
            )
            if exc_status in ("expired", "revoked"):
                report.errors.append(
                    f"判断规则 {rule_code} 引用的流程白名单事件 {source_ref}"
                    f" 已处于 {exc_status} 状态，请老板复核规则"
                )
        elif ev_type == "GRANT_REP_SCOPE":
            active_grant = session.scalar(
                text(
                    "SELECT COUNT(*) FROM std_assignments"
                    " WHERE tenant_id = :t AND grant_event_id = :eid AND valid_to IS NULL"
                ),
                {"t": tenant_id, "eid": ev_id},
            )
            if int(active_grant or 0) == 0:
                report.errors.append(
                    f"判断规则 {rule_code} 引用的归属授权事件 {source_ref} 已被撤销，请复核"
                )

    return report
