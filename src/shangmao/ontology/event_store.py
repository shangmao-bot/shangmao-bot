"""PG 事务级单轨本体事件真相源（ont_event_heads + ont_events）与确定性投影重建。

核心不变量（Claude 四轮对抗评审终审 PASS 锁定）：
1. 每次追加事件同事务先 `INSERT INTO ont_event_heads(tenant_id) VALUES (:t) ON CONFLICT DO NOTHING`
   完成租户首行创世播种，再 `SELECT ... FOR UPDATE` 串行加锁，消除并发取号空洞与哈希断链；
2. 增量写入与 rebuild 共用唯一纯确定性 `apply_event(session, event)`（严禁 `now()` / 随机值）；
3. `rebuild_from_pg_events` 仅清空重放本体投影表及 `admin_grant` 归属行，
   绝不触碰 `erp_master` 与 `legacy_unknown`；
4. 原文件 `events.jsonl` 退居为单向只读导出快照 `export_events_jsonl()`。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ontology.event_log import OntologyEvent, apply_event, load_events

GENESIS_HASH = "0" * 64
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _canonical_utc_iso(ts: datetime | str) -> str:
    """将任意时区时间戳规范化为 UTC ISO-8601（消除 PG 时区差异导致的哈希链误报）。"""
    if isinstance(ts, datetime):
        dt = ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    raw = str(ts or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return raw


def _shanghai_day(ts: datetime | str) -> date:
    if isinstance(ts, datetime):
        dt = ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
        return dt.astimezone(_SHANGHAI_TZ).date()
    raw = str(ts or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_SHANGHAI_TZ).date()


def _require_tz_aware(dt: datetime, name: str = "as_known_at") -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} 必须为带时区的 datetime（严禁传入无时区 naive 时间）")
    return dt.astimezone(timezone.utc)

# rebuild 清空重放的本体投影表顺序（先子表/引用表，后主表）
_PROJECTION_TABLES: tuple[str, ...] = (
    "ont_process_exceptions",
    "ont_role_registry",
    "ont_external_id_links",
    "ont_party_links",
    "ont_receipt_links",
    "ont_fee_links",
    "ont_settlement_links",
    "ont_fulfillment_links",
    "ont_rejected_candidates",
    "ont_link_rules",
    "ont_enabled_scenarios",
    "ont_concept_params",
    "ont_entity_attributes",
    "ont_entity_dimension_bindings",
    "ont_dimension_nodes",
    "ont_dimensions",
    "ont_entity_aliases",
    "ont_product_source_maps",
    "ont_product_packs",
    "ont_canonical_merges",
    "ont_parties",
)


@dataclass(frozen=True)
class StoredOntologyEvent:
    seq: int
    prev_hash: str
    event_hash: str
    event: OntologyEvent


def compute_event_hash(prev_hash: str, event: OntologyEvent) -> str:
    """对事件链节点做规范化 SHA-256（时间统一转 UTC ISO，跨时区 100% 确定性）。"""
    canonical_payload = json.dumps(
        event.payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    material = "|".join(
        (
            prev_hash,
            event.event_id,
            event.tenant_id,
            event.event_type,
            _canonical_utc_iso(event.occurred_at),
            event.actor,
            event.evidence_ref,
            canonical_payload,
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def append_and_apply_event(session: Session, event: OntologyEvent) -> StoredOntologyEvent:
    """在当前事务内串行锁定租户事件头 -> 追加 ont_events -> 同事务执行唯一 apply_event()。"""
    norm_event = event.model_copy(
        update={"occurred_at": _canonical_utc_iso(event.occurred_at)}
    )
    # 1) 租户事件头创世播种（幂等，无竞态）
    session.execute(
        text(
            "INSERT INTO ont_event_heads (tenant_id, updated_at)"
            " VALUES (:t, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id) DO NOTHING"
        ),
        {"t": norm_event.tenant_id, "at": norm_event.occurred_at},
    )

    # 2) 按租户串行加行锁，杜绝并发取号空洞与 prev_hash 分叉
    head_row = session.execute(
        text(
            "SELECT last_seq, last_hash FROM ont_event_heads"
            " WHERE tenant_id = :t FOR UPDATE"
        ),
        {"t": norm_event.tenant_id},
    ).one()
    next_seq = int(head_row[0]) + 1
    prev_hash = str(head_row[1])
    event_hash = compute_event_hash(prev_hash, norm_event)

    # 3) 只追加写入 ont_events
    session.execute(
        text(
            "INSERT INTO ont_events"
            " (event_id, tenant_id, seq, event_type, occurred_at,"
            "  prev_hash, event_hash, payload, actor, evidence_ref)"
            " VALUES (:eid, :t, :seq, :etype, CAST(:at AS timestamptz),"
            "         :phash, :ehash, :payload, :actor, :evref)"
        ),
        {
            "eid": norm_event.event_id,
            "t": norm_event.tenant_id,
            "seq": next_seq,
            "etype": norm_event.event_type,
            "at": norm_event.occurred_at,
            "phash": prev_hash,
            "ehash": event_hash,
            "payload": Jsonb(norm_event.payload),
            "actor": norm_event.actor,
            "evref": norm_event.evidence_ref,
        },
    )

    # 4) 推进租户事件头
    session.execute(
        text(
            "UPDATE ont_event_heads"
            " SET last_seq = :seq, last_hash = :ehash, updated_at = CAST(:at AS timestamptz)"
            " WHERE tenant_id = :t"
        ),
        {
            "t": norm_event.tenant_id,
            "seq": next_seq,
            "ehash": event_hash,
            "at": norm_event.occurred_at,
        },
    )

    # 5) 同事务物化投影（与 rebuild 共用唯一纯确定性 apply_event）
    apply_event(session, norm_event)
    return StoredOntologyEvent(
        seq=next_seq,
        prev_hash=prev_hash,
        event_hash=event_hash,
        event=norm_event,
    )


def load_pg_events(session: Session, tenant_id: str) -> list[StoredOntologyEvent]:
    """按 seq 严格升序读取租户全部 PG 真相事件（时间戳规范化为 UTC ISO）。"""
    rows = session.execute(
        text(
            "SELECT seq, event_id, tenant_id, event_type, occurred_at,"
            "       prev_hash, event_hash, payload, actor, evidence_ref"
            " FROM ont_events"
            " WHERE tenant_id = :t"
            " ORDER BY seq ASC"
        ),
        {"t": tenant_id},
    ).all()
    out: list[StoredOntologyEvent] = []
    for r in rows:
        occ = _canonical_utc_iso(r[4])
        ev = OntologyEvent(
            event_id=str(r[1]),
            tenant_id=str(r[2]),
            event_type=r[3],
            occurred_at=occ,
            actor=str(r[8]),
            evidence_ref=str(r[9] or ""),
            payload=dict(r[7] or {}),
        )
        out.append(
            StoredOntologyEvent(
                seq=int(r[0]),
                prev_hash=str(r[5]),
                event_hash=str(r[6]),
                event=ev,
            )
        )
    return out


def verify_event_chain(session: Session, tenant_id: str) -> tuple[bool, list[str]]:
    """校验本租户事件链无序号空洞且 prev_hash / event_hash 100% 连贯。"""
    events = load_pg_events(session, tenant_id)
    errors: list[str] = []
    expected_seq = 1
    expected_prev = GENESIS_HASH
    for item in events:
        if item.seq != expected_seq:
            errors.append(f"序号空洞/错序: 期望 seq={expected_seq}，实际 seq={item.seq}")
        if item.prev_hash != expected_prev:
            errors.append(
                f"事件 seq={item.seq} ({item.event.event_id}) prev_hash 断链:"
                f" 期望 {expected_prev[:12]}，实际 {item.prev_hash[:12]}"
            )
        # 仅迁移 0027 自动写入的 BACKFILL_MARKER 由 PG 内核计算哈希（强绑 actor + event_type）
        if not (
            item.event.actor == "migration:0027"
            and item.event.event_type == "BACKFILL_MARKER"
        ):
            recalc = compute_event_hash(item.prev_hash, item.event)
            if item.event_hash != recalc:
                # 兼容时区格式微小差异（+00:00 vs Z）不误报，仅对原始落库哈希做严格比对
                if item.event.occurred_at.endswith("+00:00"):
                    alt_ev = item.event.model_copy(
                        update={"occurred_at": item.event.occurred_at[:-6] + "Z"}
                    )
                    if compute_event_hash(item.prev_hash, alt_ev) != item.event_hash:
                        errors.append(
                            f"事件 seq={item.seq} ({item.event.event_id}) event_hash 篡改"
                        )
                else:
                    errors.append(f"事件 seq={item.seq} ({item.event.event_id}) event_hash 篡改")
        expected_seq = item.seq + 1
        expected_prev = item.event_hash

    head = session.execute(
        text("SELECT last_seq, last_hash FROM ont_event_heads WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).first()
    if (
        events
        and head is not None
        and (int(head[0]) != events[-1].seq or str(head[1]) != events[-1].event_hash)
    ):
        errors.append("ont_event_heads 指针与 ont_events 末尾不一致")
    return (len(errors) == 0, errors)


def import_jsonl_events_to_pg(
    session: Session, tenant_id: str, jsonl_path: Path
) -> dict[str, int]:
    """将历史 events.jsonl 幂等迁入 PG `ont_events` 真相源（按 event_id 去重，零覆盖）。"""
    file_events = load_events(jsonl_path, tenant_id=tenant_id)
    existing_ids = {
        str(r[0])
        for r in session.execute(
            text("SELECT event_id FROM ont_events WHERE tenant_id = :t"),
            {"t": tenant_id},
        ).all()
    }
    imported = 0
    skipped = 0
    for ev in file_events:
        if ev.event_id in existing_ids:
            skipped += 1
            continue
        append_and_apply_event(session, ev)
        existing_ids.add(ev.event_id)
        imported += 1
    return {
        "file_events": len(file_events),
        "imported": imported,
        "skipped_existing": skipped,
    }


def rebuild_from_pg_events(
    session: Session,
    tenant_id: str,
    *,
    force_empty_rebuild: bool = False,
) -> int:
    """清空本租户全部本体投影表与 admin_grant 归属行后，按 seq 重放 ont_events。

    安全门禁：
    - 若 PG `ont_events` 尚无任何非迁移业务事件，但既有投影表非空，默认拒绝清空以防误抹旧数据
      （需先执行 `import_jsonl_events_to_pg` 合流，或显式传 `force_empty_rebuild=True`）；
    - 绝不触碰 std_assignments 中的 erp_master 与 legacy_unknown 行；
    - 因 ont_process_exceptions / ont_role_registry 对应用角色撤销了 DELETE，
      本维护函数需在表所有者/维护会话下执行。
    """
    events = load_pg_events(session, tenant_id)
    biz_events = [e for e in events if e.event.event_type != "BACKFILL_MARKER"]
    if not biz_events and not force_empty_rebuild:
        non_empty_tables: list[str] = []
        for tbl in _PROJECTION_TABLES:
            cnt = int(
                session.scalar(
                    text(f"SELECT COUNT(*) FROM {tbl} WHERE tenant_id = :t"),
                    {"t": tenant_id},
                )
                or 0
            )
            if cnt > 0:
                non_empty_tables.append(f"{tbl}({cnt})")
        if non_empty_tables:
            raise ValueError(
                "安全阻断：ont_events 尚无业务事件，但投影表已含历史数据 "
                f"{', '.join(non_empty_tables[:6])}。直接 rebuild-pg 会抹除历史投影！"
                "请先执行 `smb ontology import-events-to-pg` 迁入旧 events.jsonl"
                "（或显式传入 --force-empty-rebuild）。"
            )

    for tbl in _PROJECTION_TABLES:
        session.execute(text(f"DELETE FROM {tbl} WHERE tenant_id = :t"), {"t": tenant_id})

    # 局部重放：仅清空由事件产生的 admin_grant 归属行
    session.execute(
        text(
            "DELETE FROM std_assignments"
            " WHERE tenant_id = :t AND assignment_source = 'admin_grant'"
        ),
        {"t": tenant_id},
    )

    for item in events:
        apply_event(session, item.event)
    return len(events)


def export_events_jsonl(
    session: Session,
    tenant_id: str,
    out_path: Path,
    *,
    overwrite: bool = False,
) -> int:
    """将 PG ont_events 单向导出为只读 JSONL 快照（目标已存在时默认拒绝覆盖，防误抹旧真相文件）。"""
    if out_path.exists() and not overwrite:
        raise FileExistsError(
            f"安全阻断：导出目标已存在 ({out_path})，拒绝静默覆盖；"
            "请更换输出路径或显式传入 overwrite=True / --overwrite。"
        )
    events = load_pg_events(session, tenant_id)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "seq": item.seq,
                "prev_hash": item.prev_hash,
                "event_hash": item.event_hash,
                **item.event.model_dump(),
            },
            ensure_ascii=False,
        )
        for item in events
    ]
    out_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(events)


def preview_assignment_backfill(session: Session, tenant_id: str) -> dict[str, Any]:
    """dry-run 预检：支持 0027 迁移前与迁移后双模式，评估会被 0028 业务员 RLS 隐藏的归属明细。"""
    has_src_col = bool(
        session.scalar(
            text(
                "SELECT EXISTS ("
                "  SELECT 1 FROM information_schema.columns"
                "  WHERE table_schema = 'public'"
                "    AND table_name = 'std_assignments'"
                "    AND column_name = 'assignment_source'"
                ")"
            )
        )
    )
    if not has_src_col:
        # 迁移前只读模拟：直接对照 raw_documents 计算升级到 0027 后的回填归属落点
        sim_rows = session.execute(
            text(
                "SELECT a.assignment_id, a.rep_user_id, a.customer_id,"
                "       c.external_code, c.name, a.product_line_id, a.valid_from,"
                "       a.valid_to,"
                "       EXISTS ("
                "         SELECT 1 FROM raw_documents rd"
                "         WHERE rd.tenant_id = a.tenant_id"
                "           AND rd.doc_type = 'assignments'"
                "           AND COALESCE(rd.payload->>'assignment_source',"
                "                        rd.payload->>'provenance', '')"
                "               IN ('erp_master', 'stores_master')"
                "           AND COALESCE(rd.payload->>'customer_name', '') = c.name"
                "           AND COALESCE(rd.payload->>'rep_user_id', '') = a.rep_user_id"
                "       ) AS has_master_proof"
                " FROM std_assignments a"
                " JOIN std_customers c"
                "   ON c.tenant_id = a.tenant_id AND c.customer_id = a.customer_id"
                " WHERE a.tenant_id = :t"
                " ORDER BY a.rep_user_id, c.name, a.assignment_id"
            ),
            {"t": tenant_id},
        ).all()
        today_d = datetime.now(_SHANGHAI_TZ).date()
        by_src: dict[str, dict[str, int]] = {}
        impacted_pre: list[dict[str, Any]] = []
        rep_legacy_cids: dict[str, set[int]] = {}
        rep_verified_cids: dict[str, set[int]] = {}
        for r in sim_rows:
            src_key = "erp_master" if bool(r[8]) else "legacy_unknown"
            vf_d = r[6] if isinstance(r[6], date) else date.fromisoformat(str(r[6])[:10])
            vt_d = (
                None
                if r[7] is None
                else (r[7] if isinstance(r[7], date) else date.fromisoformat(str(r[7])[:10]))
            )
            is_act = vf_d <= today_d and (vt_d is None or vt_d >= today_d)
            entry = by_src.setdefault(src_key, {"total": 0, "active": 0})
            entry["total"] += 1
            if is_act:
                entry["active"] += 1
                rep_s = str(r[1])
                cid_i = int(r[2])
                if src_key == "legacy_unknown":
                    rep_legacy_cids.setdefault(rep_s, set()).add(cid_i)
                    impacted_pre.append(
                        {
                            "assignment_id": int(r[0]),
                            "rep_user_id": rep_s,
                            "customer_id": cid_i,
                            "customer_code": str(r[3] or ""),
                            "customer_name": str(r[4]),
                            "product_line_id": str(r[5]),
                            "valid_from": str(r[6]),
                        }
                    )
                else:
                    rep_verified_cids.setdefault(rep_s, set()).add(cid_i)
        reps_pre = sorted(rep_legacy_cids.keys())
        reps_summary_pre = [
            {
                "rep_user_id": rep_s,
                "legacy_active_store_count": len(rep_legacy_cids[rep_s]),
                "verified_active_store_count": len(rep_verified_cids.get(rep_s, set())),
                "will_lose_all_visibility": len(rep_verified_cids.get(rep_s, set())) == 0,
            }
            for rep_s in reps_pre
        ]
        return {
            "tenant_id": tenant_id,
            "mode": "pre_0027_simulation",
            "by_source": by_src,
            "legacy_unknown_active_count": len(impacted_pre),
            "impacted_rep_count": len(reps_pre),
            "impacted_reps": reps_pre,
            "impacted_reps_summary": reps_summary_pre,
            "impacted_rows": impacted_pre,
            "safe_to_flip_rls": len(impacted_pre) == 0,
        }

    sh_today_sql = "(CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"
    counts_rows = session.execute(
        text(
            "SELECT assignment_source, COUNT(*) AS total,"
            "       COUNT(*) FILTER ("
            f"          WHERE valid_from <= {sh_today_sql}"
            f"            AND (valid_to IS NULL OR valid_to >= {sh_today_sql})"
            "       ) AS active_count"
            " FROM std_assignments"
            " WHERE tenant_id = :t"
            " GROUP BY assignment_source"
            " ORDER BY assignment_source"
        ),
        {"t": tenant_id},
    ).all()
    by_source = {
        str(r[0]): {"total": int(r[1]), "active": int(r[2])}
        for r in counts_rows
    }

    verified_by_rep = {
        str(r[0]): int(r[1])
        for r in session.execute(
            text(
                "SELECT rep_user_id, COUNT(DISTINCT customer_id)"
                " FROM std_assignments"
                " WHERE tenant_id = :t"
                "   AND assignment_source IN ('erp_master', 'admin_grant')"
                f"  AND valid_from <= {sh_today_sql}"
                f"  AND (valid_to IS NULL OR valid_to >= {sh_today_sql})"
                " GROUP BY rep_user_id"
            ),
            {"t": tenant_id},
        ).all()
    }

    legacy_rows = session.execute(
        text(
            "SELECT a.assignment_id, a.rep_user_id, a.customer_id,"
            "       c.external_code, c.name, a.product_line_id, a.valid_from"
            " FROM std_assignments a"
            " JOIN std_customers c"
            "   ON c.tenant_id = a.tenant_id AND c.customer_id = a.customer_id"
            " WHERE a.tenant_id = :t"
            "   AND a.assignment_source = 'legacy_unknown'"
            f"  AND a.valid_from <= {sh_today_sql}"
            f"  AND (a.valid_to IS NULL OR a.valid_to >= {sh_today_sql})"
            " ORDER BY a.rep_user_id, c.name, a.assignment_id"
        ),
        {"t": tenant_id},
    ).all()
    impacted_rows = [
        {
            "assignment_id": int(r[0]),
            "rep_user_id": str(r[1]),
            "customer_id": int(r[2]),
            "customer_code": str(r[3] or ""),
            "customer_name": str(r[4]),
            "product_line_id": str(r[5]),
            "valid_from": str(r[6]),
        }
        for r in legacy_rows
    ]
    legacy_cids_by_rep: dict[str, set[int]] = {}
    for r in legacy_rows:
        legacy_cids_by_rep.setdefault(str(r[1]), set()).add(int(r[2]))
    impacted_reps: list[str] = sorted(legacy_cids_by_rep.keys())
    impacted_reps_summary = [
        {
            "rep_user_id": rep_s,
            "legacy_active_store_count": len(legacy_cids_by_rep[rep_s]),
            "verified_active_store_count": verified_by_rep.get(rep_s, 0),
            "will_lose_all_visibility": verified_by_rep.get(rep_s, 0) == 0,
        }
        for rep_s in impacted_reps
    ]
    return {
        "tenant_id": tenant_id,
        "mode": "post_0027_actual",
        "by_source": by_source,
        "legacy_unknown_active_count": len(impacted_rows),
        "impacted_rep_count": len(impacted_reps),
        "impacted_reps": impacted_reps,
        "impacted_reps_summary": impacted_reps_summary,
        "impacted_rows": impacted_rows,
        "safe_to_flip_rls": len(impacted_rows) == 0,
    }


def sync_role_ontologies_to_pg(
    session: Session,
    tenant_id: str,
    *,
    actor: str = "system:role_sync",
    occurred_at: str | None = None,
    roles_dir: Path | None = None,
) -> list[StoredOntologyEvent]:
    """将 configs_v2/roles/*.yaml 版本与 SHA-256 单向同步登记到 ont_role_registry。"""
    from shangmao.roles.ontology import default_roles_dir, load_all_role_ontologies

    base_dir = roles_dir or default_roles_dir()
    specs = load_all_role_ontologies(base_dir)
    existing = {
        str(r[0]): (str(r[1]), str(r[2]), r[3])
        for r in session.execute(
            text(
                "SELECT role_id, version, yaml_sha256, retired_at"
                " FROM ont_role_registry WHERE tenant_id = :t"
            ),
            {"t": tenant_id},
        ).all()
    }
    ts = occurred_at or datetime.now(timezone.utc).isoformat()
    emitted: list[StoredOntologyEvent] = []
    for role_id in sorted(specs.keys()):
        spec = specs[role_id]
        yaml_path = base_dir / f"{role_id}.yaml"
        sha = (
            hashlib.sha256(yaml_path.read_bytes()).hexdigest()
            if yaml_path.is_file()
            else hashlib.sha256(
                json.dumps(spec.to_dict(), sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
        )
        ver = str(spec.schema_version)
        cur = existing.get(role_id)
        if cur is not None and cur[0] == ver and cur[1] == sha and cur[2] is None:
            continue
        ev = OntologyEvent(
            tenant_id=tenant_id,
            event_type="UPSERT_ROLE",
            occurred_at=ts,
            actor=actor,
            evidence_ref=f"role_yaml://{role_id}.yaml#sha256:{sha[:12]}",
            payload={
                "role_id": role_id,
                "version": ver,
                "yaml_sha256": sha,
                "retired_at": None,
            },
        )
        emitted.append(append_and_apply_event(session, ev))
    return emitted


# ── 双时间轴防穿越查询（Bi-Temporal: business_date × as_known_at · Wave 3.5）────


def query_assignments_bitemporal(
    session: Session,
    tenant_id: str,
    *,
    customer_ids: list[int],
    business_date: date,
    as_known_at: datetime | None = None,
    include_legacy: bool = False,
    include_history: bool = False,
) -> list[dict[str, Any]]:
    """按双时间轴查询门店归属：同时约束业务生效日(valid_from/valid_to)与系统录入认知时间(as_known_at)。

    - 当 `as_known_at is None` 时按最新已知状态查询；
    - 当传入 `as_known_at`（必须带时区）时：
      1) `erp_master` 行要求关联批次 `LEAST(sb.created_at, sb.data_cutoff_at) <= as_known_at`；
      2) `admin_grant` 行由 `ont_events(occurred_at <= as_known_at)` 还原当时已知的授/撤状态，
         彻底杜绝“事后补录归属穿越污染历史回测”；
      3) `include_history=True` 时一并返回 `business_date` 前闭合的历史行（供换人识别）。
    """
    if not customer_ids:
        return []
    active_cond = "" if include_history else " AND (valid_to IS NULL OR valid_to >= :bd)"
    if as_known_at is None:
        src_cond = (
            ""
            if include_legacy
            else " AND assignment_source IN ('erp_master', 'admin_grant')"
        )
        rows = session.execute(
            text(
                "SELECT assignment_id, customer_id, rep_user_id, product_line_id,"
                "       valid_from, valid_to, assignment_source"
                " FROM std_assignments"
                " WHERE tenant_id = :t"
                "   AND customer_id = ANY(:cids)"
                "   AND valid_from <= :bd"
                f"  {active_cond}"
                f"  {src_cond}"
                " ORDER BY valid_from DESC, assignment_id DESC"
            ),
            {"t": tenant_id, "cids": list(customer_ids), "bd": business_date},
        ).all()
        return [
            {
                "assignment_id": int(r[0]),
                "customer_id": int(r[1]),
                "rep_user_id": str(r[2]),
                "product_line_id": str(r[3]),
                "valid_from": r[4],
                "valid_to": r[5],
                "assignment_source": str(r[6]),
            }
            for r in rows
        ]

    known_utc = _require_tz_aware(as_known_at, "as_known_at")
    active_cond_a = "" if include_history else " AND (a.valid_to IS NULL OR a.valid_to >= :bd)"
    # 1) erp_master（及可选 legacy_unknown）：取批次 created_at 与 data_cutoff_at 较早者防穿越
    results: list[dict[str, Any]] = []
    master_rows = session.execute(
        text(
            "SELECT a.assignment_id, a.customer_id, a.rep_user_id, a.product_line_id,"
            "       a.valid_from, a.valid_to, a.assignment_source"
            " FROM std_assignments a"
            " LEFT JOIN sync_batches sb ON sb.batch_id = a.import_batch_id"
            " WHERE a.tenant_id = :t"
            "   AND a.customer_id = ANY(:cids)"
            "   AND a.valid_from <= :bd"
            f"  {active_cond_a}"
            "   AND ("
            "       (a.assignment_source = 'erp_master'"
            "        AND LEAST(sb.created_at, sb.data_cutoff_at) <= :known)"
            + (
                " OR a.assignment_source = 'legacy_unknown'"
                if include_legacy
                else ""
            )
            + "   )"
            " ORDER BY a.valid_from DESC, a.assignment_id DESC"
        ),
        {
            "t": tenant_id,
            "cids": list(customer_ids),
            "bd": business_date,
            "known": known_utc,
        },
    ).all()
    for r in master_rows:
        results.append(
            {
                "assignment_id": int(r[0]),
                "customer_id": int(r[1]),
                "rep_user_id": str(r[2]),
                "product_line_id": str(r[3]),
                "valid_from": r[4],
                "valid_to": r[5],
                "assignment_source": str(r[6]),
            }
        )

    # 2) admin_grant：按 ont_events(occurred_at <= as_known_at) 确定性重放当时已知授/撤状态
    cid_set = {int(c) for c in customer_ids}
    ev_rows = session.execute(
        text(
            "SELECT event_id, event_type, occurred_at, payload"
            " FROM ont_events"
            " WHERE tenant_id = :t"
            "   AND event_type IN ('GRANT_REP_SCOPE', 'REVOKE_REP_SCOPE')"
            "   AND occurred_at <= :known"
            " ORDER BY seq ASC"
        ),
        {"t": tenant_id, "known": known_utc},
    ).all()
    grants_by_ev: dict[str, dict[str, Any]] = {}
    for ev_id, ev_type, occ_at, payload_raw in ev_rows:
        p = dict(payload_raw or {})
        sh_day = _shanghai_day(occ_at)
        if ev_type == "GRANT_REP_SCOPE":
            cid = int(p.get("customer_id") or 0)
            if cid not in cid_set:
                continue
            vf = (
                date.fromisoformat(str(p["valid_from"])[:10])
                if p.get("valid_from")
                else sh_day
            )
            vt_raw = p.get("valid_to")
            vt = date.fromisoformat(str(vt_raw)[:10]) if vt_raw else None
            grants_by_ev[str(ev_id)] = {
                "assignment_id": 0,
                "customer_id": cid,
                "rep_user_id": str(p.get("rep_user_id") or "").strip(),
                "product_line_id": str(p.get("product_line_id") or "ALL").strip() or "ALL",
                "valid_from": vf,
                "valid_to": vt,
                "assignment_source": "admin_grant",
                "grant_event_id": str(ev_id),
            }
        elif ev_type == "REVOKE_REP_SCOPE":
            close_d = (
                date.fromisoformat(str(p["valid_to"])[:10])
                if p.get("valid_to")
                else sh_day
            )
            geid = str(p.get("grant_event_id") or "").strip()
            if geid and geid in grants_by_ev and grants_by_ev[geid]["valid_to"] is None:
                grants_by_ev[geid]["valid_to"] = close_d
            elif not geid:
                cid = int(p.get("customer_id") or 0)
                rep = str(p.get("rep_user_id") or "").strip()
                pl = str(p.get("product_line_id") or "ALL").strip() or "ALL"
                for g in grants_by_ev.values():
                    if (
                        g["customer_id"] == cid
                        and g["rep_user_id"] == rep
                        and g["product_line_id"] == pl
                        and g["valid_to"] is None
                    ):
                        g["valid_to"] = close_d

    for g in grants_by_ev.values():
        vf_g: date = g["valid_from"]
        vt_g: date | None = g["valid_to"]
        if vf_g <= business_date and (
            include_history or vt_g is None or vt_g >= business_date
        ):
            results.append(g)

    results.sort(key=lambda x: (x["valid_from"], int(x["assignment_id"])), reverse=True)
    return results


def is_exception_active_bitemporal(
    session: Session,
    tenant_id: str,
    *,
    process_code: str,
    scope_type: str,
    scope_value: str,
    business_date: date,
    as_known_at: datetime,
) -> bool:
    """双时间轴判定流程白名单：仅消费 occurred_at <= as_known_at 的事件，防历史回测穿越。"""
    known_utc = _require_tz_aware(as_known_at, "as_known_at")
    ev_rows = session.execute(
        text(
            "SELECT event_id, event_type, occurred_at, payload"
            " FROM ont_events"
            " WHERE tenant_id = :t"
            "   AND event_type IN ("
            "       'UPSERT_PROCESS_EXCEPTION', 'EXPIRE_EXCEPTION', 'REVOKE_EXCEPTION'"
            "   )"
            "   AND occurred_at <= :known"
            " ORDER BY seq ASC"
        ),
        {"t": tenant_id, "known": known_utc},
    ).all()

    state: dict[str, dict[str, Any]] = {}
    for ev_id, ev_type, occ_at, payload_raw in ev_rows:
        p = dict(payload_raw or {})
        eid = str(p.get("exception_id") or f"exc:{ev_id}")
        sh_day = _shanghai_day(occ_at)
        if ev_type == "UPSERT_PROCESS_EXCEPTION":
            vf = (
                date.fromisoformat(str(p["valid_from"])[:10])
                if p.get("valid_from")
                else sh_day
            )
            rbd = date.fromisoformat(str(p["review_by_date"])[:10])
            state[eid] = {
                "process_code": str(p.get("process_code") or "").strip(),
                "scope_type": str(p.get("scope_type") or "").strip(),
                "scope_value": str(p.get("scope_value") or "").strip(),
                "valid_from": vf,
                "review_by_date": rbd,
                "status": "active",
            }
        elif ev_type == "EXPIRE_EXCEPTION":
            if eid in state and state[eid]["status"] == "active":
                state[eid]["status"] = "expired"
        elif ev_type == "REVOKE_EXCEPTION" and eid in state:
            state[eid]["status"] = "revoked"

    for item in state.values():
        if item["status"] != "active":
            continue
        if item["process_code"] != process_code:
            continue
        if not (item["valid_from"] <= business_date <= item["review_by_date"]):
            continue
        if (item["scope_type"] == scope_type and item["scope_value"] == scope_value) or (
            item["scope_type"] == "company" and item["scope_value"] == "*"
        ):
            return True
    return False


def resolve_concept_param_bitemporal(
    session: Session,
    tenant_id: str,
    *,
    concept_key: str,
    param_key: str,
    exact_scope: str,
    as_known_at: datetime,
) -> tuple[str, Any, str] | None:
    """按 ont_events 重放 DEFINE_CONCEPT_PARAM，消除 ont_concept_params 覆盖写导致的历史值丢失。"""
    known_utc = _require_tz_aware(as_known_at, "as_known_at")
    ev_rows = session.execute(
        text(
            "SELECT payload, evidence_ref"
            " FROM ont_events"
            " WHERE tenant_id = :t"
            "   AND event_type = 'DEFINE_CONCEPT_PARAM'"
            "   AND occurred_at <= :known"
            " ORDER BY seq ASC"
        ),
        {"t": tenant_id, "known": known_utc},
    ).all()
    by_scope: dict[str, tuple[Any, str]] = {}
    for payload_raw, ev_ref in ev_rows:
        p = dict(payload_raw or {})
        if str(p.get("concept_key") or "") != concept_key:
            continue
        if str(p.get("param_key") or "") != param_key:
            continue
        sf = str(p.get("scope_filter") or "ALL").strip() or "ALL"
        if sf in (exact_scope, "ALL"):
            by_scope[sf] = (p.get("param_value"), str(ev_ref or ""))
    if exact_scope in by_scope:
        val, ref = by_scope[exact_scope]
        return (exact_scope, val, ref)
    if "ALL" in by_scope:
        val, ref = by_scope["ALL"]
        return ("ALL", val, ref)
    return None
