"""单轨本体真相源：自然键追加式事件日志（events.jsonl）与 PostgreSQL 投影器。

原则（V0.2 §5.1）：
1. events.jsonl 是唯一真相源，只追加写入；
2. PG ont_* 表是可随时清空并 rebuild 的物化投影；
3. YAML / CSV 仅作导入输入或只读导出快照，绝不双向同步。
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from shangmao.ontology.keys import dim_node_key, pack_key, party_key, source_sku_key

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _shanghai_date_from_iso(ts_str: str) -> str:
    """将 ISO 时间戳按 Asia/Shanghai 换算为业务日 YYYY-MM-DD（防 UTC 早 8 点前偏一天）。"""
    raw = str(ts_str or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_SHANGHAI_TZ).date().isoformat()
    except ValueError:
        return raw[:10]

EventType = Literal[
    "UPSERT_PARTY",
    "RETIRE_PARTY",
    "CONFIRM_PACK",
    "RETIRE_PACK",
    "CONFIRM_SOURCE_SKU_MAP",
    "RETIRE_SOURCE_SKU_MAP",
    "MERGE_ENTITY",
    "REVOKE_MERGE",
    "UPSERT_ALIAS",
    "REJECT_ALIAS",
    "UPSERT_DIMENSION",
    "UPSERT_DIMENSION_NODE",
    "RETIRE_ORG_UNIT",
    "BIND_DIMENSION",
    "REASSIGN_DIMENSION",
    "SET_ENTITY_ATTR",
    "DEFINE_CONCEPT_PARAM",
    "ENABLE_SCENARIO",
    "DISABLE_SCENARIO",
    "CONFIRM_LINK_RULE",
    "REVOKE_LINK_RULE",
    "CONFIRM_LINK_INSTANCE",
    "REVOKE_LINK_INSTANCE",
    "REJECT_CANDIDATE",
    "GRANT_REP_SCOPE",
    "REVOKE_REP_SCOPE",
    "UPSERT_PROCESS_EXCEPTION",
    "EXPIRE_EXCEPTION",
    "REVOKE_EXCEPTION",
    "UPSERT_ROLE",
    "BACKFILL_MARKER",
]


class OntologyEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    tenant_id: str = Field(min_length=1)
    event_type: EventType
    occurred_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    actor: str = Field(min_length=1)
    evidence_ref: str = ""
    payload: dict[str, Any]


def _normalize_date(value: Any, *, default_neg_inf: bool = False) -> str | None:
    if value is None or value == "":
        return "-infinity" if default_neg_inf else None
    text_val = str(value).strip()
    if text_val == "-infinity":
        return "-infinity"
    date.fromisoformat(text_val)
    return text_val


def append_event(log_path: Path, event: OntologyEvent) -> OntologyEvent:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event.model_dump(), ensure_ascii=False) + "\n")
    return event


def load_events(log_path: Path, *, tenant_id: str | None = None) -> list[OntologyEvent]:
    if not log_path.is_file():
        return []
    events: list[OntologyEvent] = []
    for line_no, raw in enumerate(log_path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                for envelope_key in ("seq", "prev_hash", "event_hash"):
                    if envelope_key in parsed:
                        parsed.pop(envelope_key)
            event = OntologyEvent.model_validate(parsed)
        except Exception as exc:
            raise ValueError(f"{log_path.name} 第 {line_no} 行事件格式有误: {exc}") from exc
        if tenant_id is None or event.tenant_id == tenant_id:
            events.append(event)
    return events


def _check_dimension_cycle(
    session: Session, tenant_id: str, node_key: str, parent_node_key: str | None
) -> int:
    if not parent_node_key:
        return 0
    if parent_node_key == node_key:
        raise ValueError(f"维度节点存在循环引用: {node_key}")
    depth = 1
    current: str | None = parent_node_key
    visited = {node_key}
    while current:
        if current in visited:
            raise ValueError(f"维度节点存在循环引用: {current}")
        visited.add(current)
        parent = session.execute(
            text(
                "SELECT parent_node_key FROM ont_dimension_nodes"
                " WHERE tenant_id = :t AND node_key = :k"
            ),
            {"t": tenant_id, "k": current},
        ).scalar_one_or_none()
        if parent is None:
            exists = session.execute(
                text(
                    "SELECT 1 FROM ont_dimension_nodes WHERE tenant_id = :t AND node_key = :k"
                ),
                {"t": tenant_id, "k": current},
            ).scalar()
            if not exists:
                raise ValueError(f"维度节点引用了不存在的上级节点: {current}")
            break
        depth += 1
        current = str(parent)
    return depth


def _apply_party(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    pk = str(p.get("party_key") or party_key(p["party_kind"], p["party_code"]))
    if ev.event_type == "RETIRE_PARTY":
        session.execute(
            text(
                "UPDATE ont_parties SET status = 'retired'"
                " WHERE tenant_id = :t AND party_key = :k"
            ),
            {"t": ev.tenant_id, "k": pk},
        )
        return
    session.execute(
        text(
            "INSERT INTO ont_parties"
            " (tenant_id, party_key, party_code, name, party_kind, status,"
            "  evidence_ref, confirmed_by, confirmed_at)"
            " VALUES (:t, :k, :code, :name, :kind, 'confirmed', :ev, :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, party_key) DO UPDATE"
            " SET party_code = EXCLUDED.party_code, name = EXCLUDED.name,"
            "     party_kind = EXCLUDED.party_kind, status = 'confirmed',"
            "     evidence_ref = EXCLUDED.evidence_ref, confirmed_by = EXCLUDED.confirmed_by,"
            "     confirmed_at = EXCLUDED.confirmed_at"
        ),
        {
            "t": ev.tenant_id,
            "k": pk,
            "code": str(p["party_code"]),
            "name": str(p["name"]),
            "kind": str(p["party_kind"]),
            "ev": ev.evidence_ref,
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )


def _apply_pack(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    units = Decimal(str(p["units_per_trade"]))
    if units <= 0:
        raise ValueError("箱规换算 units_per_trade 必须大于 0")
    pk = str(
        p.get("pack_key")
        or pack_key(p["canonical_sku"], p["unit_name"], p["base_unit"], units)
    )
    if ev.event_type == "RETIRE_PACK":
        session.execute(
            text(
                "UPDATE ont_product_packs SET status = 'retired'"
                " WHERE tenant_id = :t AND pack_key = :k"
            ),
            {"t": ev.tenant_id, "k": pk},
        )
        return
    vf = _normalize_date(p.get("valid_from"), default_neg_inf=True)
    vt = _normalize_date(p.get("valid_to"), default_neg_inf=False)
    gtin = (str(p.get("gtin") or "").strip()) or None
    if gtin:
        conflicts = session.execute(
            text(
                "SELECT canonical_sku, base_unit, units_per_trade, pack_key"
                " FROM ont_product_packs"
                " WHERE tenant_id = :t AND gtin = :g AND status = 'confirmed'"
                "   AND pack_key <> :k"
                "   AND (valid_to IS NULL OR valid_to >= CAST(:vf AS date))"
                "   AND (CAST(:vt AS date) IS NULL OR valid_from <= CAST(:vt AS date))"
            ),
            {"t": ev.tenant_id, "g": gtin, "k": pk, "vf": vf, "vt": vt},
        ).all()
        for row in conflicts:
            if (str(row[0]), str(row[1]), Decimal(str(row[2]))) != (
                str(p["canonical_sku"]),
                str(p["base_unit"]),
                units,
            ):
                raise ValueError(f"条码 {gtin} 对应商品或箱规冲突")
    session.execute(
        text(
            "INSERT INTO ont_product_packs"
            " (tenant_id, pack_key, canonical_sku, unit_name, base_unit, units_per_trade,"
            "  gtin, valid_from, valid_to, status, evidence_ref, confirmed_by, confirmed_at)"
            " VALUES (:t, :k, :sku, :u, :bu, :upt, :gtin, CAST(:vf AS date),"
            "  CAST(:vt AS date), 'confirmed', :ev, :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, pack_key) DO UPDATE"
            " SET canonical_sku = EXCLUDED.canonical_sku, unit_name = EXCLUDED.unit_name,"
            "     base_unit = EXCLUDED.base_unit, units_per_trade = EXCLUDED.units_per_trade,"
            "     gtin = EXCLUDED.gtin, valid_from = EXCLUDED.valid_from,"
            "     valid_to = EXCLUDED.valid_to, status = 'confirmed',"
            "     evidence_ref = EXCLUDED.evidence_ref, confirmed_by = EXCLUDED.confirmed_by,"
            "     confirmed_at = EXCLUDED.confirmed_at"
        ),
        {
            "t": ev.tenant_id,
            "k": pk,
            "sku": str(p["canonical_sku"]),
            "u": str(p["unit_name"]),
            "bu": str(p["base_unit"]),
            "upt": units,
            "gtin": gtin,
            "vf": vf,
            "vt": vt,
            "ev": ev.evidence_ref,
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )


def _apply_source_sku_map(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    src = str(p.get("source_system") or "default")
    ssku = str(p["source_sku"])
    sunit = str(p.get("source_unit") or "")
    vf = _normalize_date(p.get("valid_from"), default_neg_inf=True)
    vt = _normalize_date(p.get("valid_to"), default_neg_inf=False)
    mk = str(p.get("map_key") or f"{source_sku_key(src, ssku, sunit)}:{vf}")
    if ev.event_type == "RETIRE_SOURCE_SKU_MAP":
        session.execute(
            text(
                "UPDATE ont_product_source_maps"
                " SET status = 'retired', valid_to = COALESCE(valid_to, CAST(:vt AS date))"
                " WHERE tenant_id = :t AND map_key = :k"
            ),
            {"t": ev.tenant_id, "k": mk, "vt": vt},
        )
        return
    overlap = session.execute(
        text(
            "SELECT map_key, canonical_sku, pack_key FROM ont_product_source_maps"
            " WHERE tenant_id = :t AND source_system = :src AND source_sku = :ssku"
            "   AND source_unit = :su AND status = 'confirmed' AND map_key <> :mk"
            "   AND (valid_to IS NULL OR valid_to >= CAST(:vf AS date))"
            "   AND (CAST(:vt AS date) IS NULL OR valid_from <= CAST(:vt AS date))"
        ),
        {
            "t": ev.tenant_id,
            "src": src,
            "ssku": ssku,
            "su": sunit,
            "mk": mk,
            "vf": vf,
            "vt": vt,
        },
    ).first()
    if overlap is not None:
        raise ValueError(
            f"来源货号有效区间重叠: {src}/{ssku}/{sunit} 与 {overlap[0]} 冲突"
        )
    session.execute(
        text(
            "INSERT INTO ont_product_source_maps"
            " (tenant_id, map_key, source_system, source_sku, source_unit, canonical_sku,"
            "  pack_key, valid_from, valid_to, status, evidence_ref, confirmed_by, confirmed_at)"
            " VALUES (:t, :mk, :src, :ssku, :su, :csku, :pk, CAST(:vf AS date), CAST(:vt AS date),"
            "  'confirmed', :ev, :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, map_key) DO UPDATE"
            " SET canonical_sku = EXCLUDED.canonical_sku, pack_key = EXCLUDED.pack_key,"
            "     valid_from = EXCLUDED.valid_from, valid_to = EXCLUDED.valid_to,"
            "     status = 'confirmed', evidence_ref = EXCLUDED.evidence_ref,"
            "     confirmed_by = EXCLUDED.confirmed_by, confirmed_at = EXCLUDED.confirmed_at"
        ),
        {
            "t": ev.tenant_id,
            "mk": mk,
            "src": src,
            "ssku": ssku,
            "su": sunit,
            "csku": str(p["canonical_sku"]),
            "pk": str(p["pack_key"]),
            "vf": vf,
            "vt": vt,
            "ev": ev.evidence_ref,
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )


def _apply_merge(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    et = str(p["entity_type"])
    mk = str(p["member_key"])
    if ev.event_type == "REVOKE_MERGE":
        session.execute(
            text(
                "UPDATE ont_canonical_merges SET status = 'revoked'"
                " WHERE tenant_id = :t AND entity_type = :et AND member_key = :mk"
            ),
            {"t": ev.tenant_id, "et": et, "mk": mk},
        )
        return
    session.execute(
        text(
            "INSERT INTO ont_canonical_merges"
            " (tenant_id, entity_type, member_key, canonical_key, is_survivor,"
            "  status, evidence_ref, confirmed_by, confirmed_at)"
            " VALUES (:t, :et, :mk, :ck, :surv, 'confirmed', :ev, :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, entity_type, member_key) DO UPDATE"
            " SET canonical_key = EXCLUDED.canonical_key, is_survivor = EXCLUDED.is_survivor,"
            "     status = 'confirmed', evidence_ref = EXCLUDED.evidence_ref,"
            "     confirmed_by = EXCLUDED.confirmed_by, confirmed_at = EXCLUDED.confirmed_at"
        ),
        {
            "t": ev.tenant_id,
            "et": et,
            "mk": mk,
            "ck": str(p["canonical_key"]),
            "surv": bool(p.get("is_survivor", False)),
            "ev": ev.evidence_ref,
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )


def _apply_alias(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    scope = str(p.get("scope") or "company")
    owner = str(p.get("owner_user_id") or "")
    et = str(p["entity_type"])
    ek = str(p["entity_key"])
    txt = str(p["alias_text"]).strip()
    ak = str(p.get("alias_key") or f"{et}:{ek}:{scope}:{owner}:{txt}")
    status = "rejected" if ev.event_type == "REJECT_ALIAS" else str(p.get("status") or "confirmed")
    # 员工公司级确认别名强唯一：写入新归属前先将同文本的旧确认映射置为 rejected（消除假覆盖）
    if et == "rep" and scope == "company" and status == "confirmed":
        session.execute(
            text(
                "UPDATE ont_entity_aliases"
                " SET status = 'rejected',"
                "     confirmed_by = :by,"
                "     confirmed_at = CAST(:at AS timestamptz)"
                " WHERE tenant_id = :t"
                "   AND entity_type = 'rep'"
                "   AND scope = 'company'"
                "   AND alias_text = :txt"
                "   AND status = 'confirmed'"
                "   AND alias_key <> :ak"
            ),
            {
                "t": ev.tenant_id,
                "txt": txt,
                "ak": ak,
                "by": ev.actor,
                "at": ev.occurred_at,
            },
        )
    session.execute(
        text(
            "INSERT INTO ont_entity_aliases"
            " (tenant_id, alias_key, entity_type, entity_key, alias_text, scope,"
            "  owner_user_id, status, evidence_ref, confirmed_by, confirmed_at)"
            " VALUES (:t, :ak, :et, :ek, :txt, :sc, :ow, :st, :ev, :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, alias_key) DO UPDATE"
            " SET status = EXCLUDED.status, evidence_ref = EXCLUDED.evidence_ref,"
            "     confirmed_by = EXCLUDED.confirmed_by, confirmed_at = EXCLUDED.confirmed_at"
        ),
        {
            "t": ev.tenant_id,
            "ak": ak,
            "et": et,
            "ek": ek,
            "txt": txt,
            "sc": scope,
            "ow": owner,
            "st": status,
            "ev": ev.evidence_ref,
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )


def _apply_dimension(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    if ev.event_type == "UPSERT_DIMENSION":
        session.execute(
            text(
                "INSERT INTO ont_dimensions"
                " (tenant_id, dim_key, name, target_entity_type, allow_multi_bind)"
                " VALUES (:t, :dk, :n, :tet, :multi)"
                " ON CONFLICT (tenant_id, dim_key) DO UPDATE"
                " SET name = EXCLUDED.name, target_entity_type = EXCLUDED.target_entity_type,"
                "     allow_multi_bind = EXCLUDED.allow_multi_bind"
            ),
            {
                "t": ev.tenant_id,
                "dk": str(p["dim_key"]),
                "n": str(p["name"]),
                "tet": str(p.get("target_entity_type") or "customer"),
                "multi": bool(p.get("allow_multi_bind", False)),
            },
        )
        return
    if ev.event_type == "UPSERT_DIMENSION_NODE":
        nk = str(p.get("node_key") or dim_node_key(p["dim_key"], p["code"]))
        dk = str(p["dim_key"])
        parent = str(p["parent_node_key"]) if p.get("parent_node_key") else None
        depth = _check_dimension_cycle(session, ev.tenant_id, nk, parent)
        session.execute(
            text(
                "INSERT INTO ont_dimension_nodes"
                " (tenant_id, node_key, dim_key, code, name, parent_node_key, depth, retired_at)"
                " VALUES (:t, :nk, :dk, :code, :name, :parent, :depth, NULL)"
                " ON CONFLICT (tenant_id, node_key) DO UPDATE"
                " SET name = EXCLUDED.name, parent_node_key = EXCLUDED.parent_node_key,"
                "     depth = EXCLUDED.depth, retired_at = NULL"
            ),
            {
                "t": ev.tenant_id,
                "nk": nk,
                "dk": dk,
                "code": str(p["code"]),
                "name": str(p["name"]),
                "parent": parent,
                "depth": depth,
            },
        )
        # 同事务递归重算本维度下所有受影响节点及其全部后代的 path_keys 与 depth
        _recompute_dimension_path_keys(session, ev.tenant_id, dk)
        return

    if ev.event_type == "RETIRE_ORG_UNIT":
        dk = str(p.get("dim_key") or "org_unit")
        nk = str(p.get("node_key") or dim_node_key(dk, p["code"]))
        active_children = int(
            session.execute(
                text(
                    "SELECT COUNT(*) FROM ont_dimension_nodes"
                    " WHERE tenant_id = :t AND parent_node_key = :nk AND retired_at IS NULL"
                ),
                {"t": ev.tenant_id, "nk": nk},
            ).scalar_one()
        )
        if active_children > 0:
            raise ValueError(f"组织节点 {nk} 尚有 {active_children} 个未退役子节点，禁止直接退役")
        res_retire = session.execute(
            text(
                "UPDATE ont_dimension_nodes"
                " SET retired_at = CAST(:at AS timestamptz)"
                " WHERE tenant_id = :t AND node_key = :nk"
            ),
            {"t": ev.tenant_id, "nk": nk, "at": ev.occurred_at},
        )
        if int(getattr(res_retire, "rowcount", 0) or 0) == 0:
            raise ValueError(f"待退役组织节点不存在: {nk}")
        close_date = _normalize_date(
            p.get("close_date") or _shanghai_date_from_iso(ev.occurred_at)
        )
        session.execute(
            text(
                "UPDATE ont_entity_dimension_bindings"
                " SET valid_to = CAST(:cd AS date)"
                " WHERE tenant_id = :t AND node_key = :nk AND valid_to IS NULL"
            ),
            {"t": ev.tenant_id, "nk": nk, "cd": close_date},
        )
        _recompute_dimension_path_keys(session, ev.tenant_id, dk)
        return

    # BIND_DIMENSION / REASSIGN_DIMENSION
    et = str(p["entity_type"])
    ek = str(p["entity_key"])
    dk = str(p["dim_key"])
    nk = str(p.get("node_key") or dim_node_key(dk, p["node_code"]))
    vf = _normalize_date(
        p.get("valid_from"), default_neg_inf=(ev.event_type == "BIND_DIMENSION")
    )
    if vf is None:
        raise ValueError("REASSIGN_DIMENSION 必须提供明确生效日期 valid_from")
    vt = _normalize_date(p.get("valid_to"), default_neg_inf=False)
    bk = str(p.get("binding_key") or f"{et}:{ek}:{dk}:{nk}:{vf}")
    if ev.event_type == "REASSIGN_DIMENSION":
        session.execute(
            text(
                "UPDATE ont_entity_dimension_bindings"
                " SET valid_to = (CAST(:vf AS date) - INTERVAL '1 day')::date"
                " WHERE tenant_id = :t AND entity_type = :et AND entity_key = :ek"
                "   AND dim_key = :dk AND valid_from < CAST(:vf AS date)"
                "   AND (valid_to IS NULL OR valid_to >= CAST(:vf AS date))"
            ),
            {"t": ev.tenant_id, "et": et, "ek": ek, "dk": dk, "vf": vf},
        )
    allow_multi_raw = session.execute(
        text(
            "SELECT allow_multi_bind FROM ont_dimensions"
            " WHERE tenant_id = :t AND dim_key = :dk"
        ),
        {"t": ev.tenant_id, "dk": dk},
    ).scalar_one_or_none()
    allow_multi = bool(allow_multi_raw) if allow_multi_raw is not None else False
    if not allow_multi:
        if str(vf).strip().lower() == "-infinity":
            # 无生效日基线重导（-infinity）：只替换同为 -infinity 的基线绑定，
            # 绝不删除已有明确生效日期的 REASSIGN_DIMENSION 历史记录；若存在更晚有限生效期，
            # 自动将本基线绑定的 valid_to 收口至最早有限生效日前一日以防区间重叠。
            session.execute(
                text(
                    "DELETE FROM ont_entity_dimension_bindings"
                    " WHERE tenant_id = :t AND entity_type = :et AND entity_key = :ek"
                    "   AND dim_key = :dk AND binding_key <> :bk"
                    "   AND valid_from = DATE '-infinity'"
                ),
                {"t": ev.tenant_id, "et": et, "ek": ek, "dk": dk, "bk": bk},
            )
            earliest_finite = session.execute(
                text(
                    "SELECT MIN(valid_from) FROM ont_entity_dimension_bindings"
                    " WHERE tenant_id = :t AND entity_type = :et AND entity_key = :ek"
                    "   AND dim_key = :dk AND binding_key <> :bk"
                    "   AND valid_from > DATE '-infinity'"
                ),
                {"t": ev.tenant_id, "et": et, "ek": ek, "dk": dk, "bk": bk},
            ).scalar_one_or_none()
            if earliest_finite is not None:
                cap_dt = earliest_finite - timedelta(days=1)
                if vt is None or cap_dt < date.fromisoformat(str(vt)):
                    vt = cap_dt.isoformat()
        elif vt is not None:
            # 有界区间 [vf, vt] 单值维度区间减法：
            # 1) 旧起点 < vf 且旧终点 > vt（或 NULL）：截断前段至 vf-1，补回 [vt+1, old_vt] 尾段；
            # 2) 旧起点在 [vf, vt] 且旧终点 > vt（或 NULL）：起点后移至 vt+1（绝不丢尾段）；
            # 3) 完全落入 [vf, vt] 的旧绑定删除；4) 旧起点 < vf 且旧终点在 [vf, vt] 截断至 vf-1。
            vf_dt = date.fromisoformat(str(vf))
            vt_dt = date.fromisoformat(str(vt))
            tail_start = (vt_dt + timedelta(days=1)).isoformat()
            prev_end = (vf_dt - timedelta(days=1)).isoformat()
            spanning_rows = session.execute(
                text(
                    "SELECT binding_key, node_key, valid_from, valid_to,"
                    "       source, evidence_ref, confirmed_by, confirmed_at"
                    " FROM ont_entity_dimension_bindings"
                    " WHERE tenant_id = :t AND entity_type = :et AND entity_key = :ek"
                    "   AND dim_key = :dk AND binding_key <> :bk"
                    "   AND valid_from < CAST(:vf AS date)"
                    "   AND (valid_to IS NULL OR valid_to > CAST(:vt AS date))"
                ),
                {
                    "t": ev.tenant_id,
                    "et": et,
                    "ek": ek,
                    "dk": dk,
                    "bk": bk,
                    "vf": vf,
                    "vt": vt,
                },
            ).mappings().all()
            # 1) 完全包含在 [vf, vt] 内的旧绑定删除
            session.execute(
                text(
                    "DELETE FROM ont_entity_dimension_bindings"
                    " WHERE tenant_id = :t AND entity_type = :et AND entity_key = :ek"
                    "   AND dim_key = :dk AND binding_key <> :bk"
                    "   AND valid_from >= CAST(:vf AS date)"
                    "   AND valid_to IS NOT NULL AND valid_to <= CAST(:vt AS date)"
                ),
                {
                    "t": ev.tenant_id,
                    "et": et,
                    "ek": ek,
                    "dk": dk,
                    "bk": bk,
                    "vf": vf,
                    "vt": vt,
                },
            )
            # 2) 起点在 [vf, vt] 内但延伸到 vt 之后的旧绑定：保留尾段，起点推迟至 vt + 1 天
            session.execute(
                text(
                    "UPDATE ont_entity_dimension_bindings"
                    " SET valid_from = CAST(:tail_start AS date)"
                    " WHERE tenant_id = :t AND entity_type = :et AND entity_key = :ek"
                    "   AND dim_key = :dk AND binding_key <> :bk"
                    "   AND valid_from >= CAST(:vf AS date)"
                    "   AND valid_from <= CAST(:vt AS date)"
                    "   AND (valid_to IS NULL OR valid_to > CAST(:vt AS date))"
                ),
                {
                    "t": ev.tenant_id,
                    "et": et,
                    "ek": ek,
                    "dk": dk,
                    "bk": bk,
                    "vf": vf,
                    "vt": vt,
                    "tail_start": tail_start,
                },
            )
            # 3) 起点 < vf 且与 [vf, vt] 重叠的旧绑定截断至 vf - 1 天
            session.execute(
                text(
                    "UPDATE ont_entity_dimension_bindings"
                    " SET valid_to = CAST(:prev_end AS date)"
                    " WHERE tenant_id = :t AND entity_type = :et AND entity_key = :ek"
                    "   AND dim_key = :dk AND binding_key <> :bk"
                    "   AND valid_from < CAST(:vf AS date)"
                    "   AND (valid_to IS NULL OR valid_to >= CAST(:vf AS date))"
                ),
                {
                    "t": ev.tenant_id,
                    "et": et,
                    "ek": ek,
                    "dk": dk,
                    "bk": bk,
                    "vf": vf,
                    "prev_end": prev_end,
                },
            )
            # 4) 为跨越整个 [vf, vt] 的长旧绑定补回 [vt + 1 天, old_vt] 尾段
            for srow in spanning_rows:
                old_bk = str(srow["binding_key"])
                tail_bk = f"{old_bk}:tail:{tail_start}"
                old_vt = srow["valid_to"].isoformat() if srow["valid_to"] is not None else None
                session.execute(
                    text(
                        "INSERT INTO ont_entity_dimension_bindings"
                        " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key,"
                        "  valid_from, valid_to, source, evidence_ref, confirmed_by, confirmed_at)"
                        " VALUES (:t, :tbk, :et, :ek, :dk, :nk, CAST(:vf AS date),"
                        "  CAST(:vt AS date), :src, :ev, :by, :at)"
                        " ON CONFLICT (tenant_id, binding_key) DO UPDATE"
                        " SET node_key = EXCLUDED.node_key, valid_from = EXCLUDED.valid_from,"
                        "     valid_to = EXCLUDED.valid_to"
                    ),
                    {
                        "t": ev.tenant_id,
                        "tbk": tail_bk,
                        "et": et,
                        "ek": ek,
                        "dk": dk,
                        "nk": str(srow["node_key"]),
                        "vf": tail_start,
                        "vt": old_vt,
                        "src": str(srow["source"] or "manual"),
                        "ev": srow["evidence_ref"],
                        "by": srow["confirmed_by"],
                        "at": srow["confirmed_at"],
                    },
                )
        else:
            # 无上界有限生效日 [vf, +inf) 单值维度防重叠双计：同起点/更晚起点重叠旧绑定清理，
            # 更早起点旧绑定在新区间起点前一日截断，确保同一实体同维度时点唯一。
            session.execute(
                text(
                    "DELETE FROM ont_entity_dimension_bindings"
                    " WHERE tenant_id = :t AND entity_type = :et AND entity_key = :ek"
                    "   AND dim_key = :dk AND binding_key <> :bk"
                    "   AND valid_from >= CAST(:vf AS date)"
                    "   AND (valid_to IS NULL OR valid_to >= CAST(:vf AS date))"
                ),
                {
                    "t": ev.tenant_id,
                    "et": et,
                    "ek": ek,
                    "dk": dk,
                    "bk": bk,
                    "vf": vf,
                },
            )
            session.execute(
                text(
                    "UPDATE ont_entity_dimension_bindings"
                    " SET valid_to = (CAST(:vf AS date) - INTERVAL '1 day')::date"
                    " WHERE tenant_id = :t AND entity_type = :et AND entity_key = :ek"
                    "   AND dim_key = :dk AND binding_key <> :bk"
                    "   AND valid_from < CAST(:vf AS date)"
                    "   AND (valid_to IS NULL OR valid_to >= CAST(:vf AS date))"
                ),
                {
                    "t": ev.tenant_id,
                    "et": et,
                    "ek": ek,
                    "dk": dk,
                    "bk": bk,
                    "vf": vf,
                },
            )
    session.execute(
        text(
            "INSERT INTO ont_entity_dimension_bindings"
            " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key,"
            "  valid_from, valid_to, source, evidence_ref, confirmed_by, confirmed_at)"
            " VALUES (:t, :bk, :et, :ek, :dk, :nk, CAST(:vf AS date), CAST(:vt AS date),"
            "  :src, :ev, :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, binding_key) DO UPDATE"
            " SET node_key = EXCLUDED.node_key, valid_to = EXCLUDED.valid_to,"
            "     evidence_ref = EXCLUDED.evidence_ref, confirmed_by = EXCLUDED.confirmed_by,"
            "     confirmed_at = EXCLUDED.confirmed_at"
        ),
        {
            "t": ev.tenant_id,
            "bk": bk,
            "et": et,
            "ek": ek,
            "dk": dk,
            "nk": nk,
            "vf": vf,
            "vt": vt,
            "src": str(p.get("source") or "manual"),
            "ev": ev.evidence_ref,
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )


def _apply_attr(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    vtype = str(p["value_type"])
    val = p["value"]
    vf = _normalize_date(p.get("valid_from"), default_neg_inf=True)
    vt = _normalize_date(p.get("valid_to"), default_neg_inf=False)
    ak = str(
        p.get("attr_record_key")
        or f"{p['entity_type']}:{p['entity_key']}:{p['attr_key']}:{vf}"
    )
    session.execute(
        text(
            "INSERT INTO ont_entity_attributes"
            " (tenant_id, attr_record_key, entity_type, entity_key, attr_key, value_type,"
            "  value_text, value_num, value_bool, value_date, valid_from, valid_to,"
            "  evidence_ref, confirmed_by, confirmed_at)"
            " VALUES (:t, :rk, :et, :ek, :ak, :vt_type, :vtxt, :vnum, :vbool, CAST(:vdate AS date),"
            "  CAST(:vf AS date), CAST(:vt AS date), :ev, :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, attr_record_key) DO UPDATE"
            " SET value_type = EXCLUDED.value_type, value_text = EXCLUDED.value_text,"
            "     value_num = EXCLUDED.value_num, value_bool = EXCLUDED.value_bool,"
            "     value_date = EXCLUDED.value_date, valid_to = EXCLUDED.valid_to,"
            "     evidence_ref = EXCLUDED.evidence_ref, confirmed_by = EXCLUDED.confirmed_by,"
            "     confirmed_at = EXCLUDED.confirmed_at"
        ),
        {
            "t": ev.tenant_id,
            "rk": ak,
            "et": str(p["entity_type"]),
            "ek": str(p["entity_key"]),
            "ak": str(p["attr_key"]),
            "vt_type": vtype,
            "vtxt": str(val) if vtype == "text" else None,
            "vnum": Decimal(str(val)) if vtype == "number" else None,
            "vbool": bool(val) if vtype == "bool" else None,
            "vdate": _normalize_date(val) if vtype == "date" else None,
            "vf": vf,
            "vt": vt,
            "ev": ev.evidence_ref,
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )


def _apply_concept_or_scenario(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    if ev.event_type == "DEFINE_CONCEPT_PARAM":
        session.execute(
            text(
                "INSERT INTO ont_concept_params"
                " (tenant_id, concept_key, param_key, param_value, scope_filter,"
                "  evidence_ref, confirmed_by, confirmed_at)"
                " VALUES (:t, :ck, :pk, :val, :sc, :ev, :by, CAST(:at AS timestamptz))"
                " ON CONFLICT (tenant_id, concept_key, param_key, scope_filter) DO UPDATE"
                " SET param_value = EXCLUDED.param_value, evidence_ref = EXCLUDED.evidence_ref,"
                "     confirmed_by = EXCLUDED.confirmed_by, confirmed_at = EXCLUDED.confirmed_at"
            ),
            {
                "t": ev.tenant_id,
                "ck": str(p["concept_key"]),
                "pk": str(p["param_key"]),
                "val": Jsonb(p["param_value"]),
                "sc": str(p.get("scope_filter") or "ALL"),
                "ev": ev.evidence_ref,
                "by": ev.actor,
                "at": ev.occurred_at,
            },
        )
        return
    enabled = ev.event_type == "ENABLE_SCENARIO"
    session.execute(
        text(
            "INSERT INTO ont_enabled_scenarios"
            " (tenant_id, template_id, title, params, enabled, confirmed_by, confirmed_at)"
            " VALUES (:t, :tid, :title, :params, :en, :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, template_id) DO UPDATE"
            " SET title = EXCLUDED.title, params = EXCLUDED.params,"
            "     enabled = EXCLUDED.enabled, confirmed_by = EXCLUDED.confirmed_by,"
            "     confirmed_at = EXCLUDED.confirmed_at"
        ),
        {
            "t": ev.tenant_id,
            "tid": str(p["template_id"]),
            "title": str(p.get("title") or p["template_id"]),
            "params": Jsonb(p.get("params") or {}),
            "en": enabled,
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )


_LINK_TABLES_BY_TYPE: dict[str, str] = {
    "FULFILLS_ORDER_LINE": "ont_fulfillment_links",
    "SETTLES_DOCUMENT": "ont_settlement_links",
    "FEE_FOR_ENTITY": "ont_fee_links",
    "PAID_BY_RECEIPT": "ont_receipt_links",
    "PARTY_OF": "ont_party_links",
    "EXTERNAL_ID_OF": "ont_external_id_links",
}


def _upsert_typed_link(
    session: Session,
    tenant_id: str,
    link_type: str,
    row: dict[str, Any],
    *,
    status: str,
    rule_id: str | None,
    rule_version: int | None,
    evidence_ref: str,
    actor: str,
    occurred_at: str,
    preserve_instance: bool,
) -> None:
    where_guard = (
        f" WHERE {_LINK_TABLES_BY_TYPE[link_type]}.status <> 'confirmed_by_instance'"
        if preserve_instance
        else ""
    )
    common = {
        "t": tenant_id,
        "lk": str(row["link_key"]),
        "st": status,
        "rid": rule_id,
        "rv": rule_version,
        "ev": evidence_ref,
        "by": actor,
        "at": occurred_at,
    }
    if link_type == "FULFILLS_ORDER_LINE":
        session.execute(
            text(
                "INSERT INTO ont_fulfillment_links"
                " (tenant_id, link_key, source_kind, from_line_key, to_order_line_key,"
                "  status, rule_id, rule_version, evidence_ref, confirmed_by, confirmed_at)"
                " VALUES (:t, :lk, :sk, :flk, :tolk, :st, :rid, :rv, :ev,"
                "  :by, CAST(:at AS timestamptz))"
                " ON CONFLICT (tenant_id, link_key) DO UPDATE"
                " SET source_kind = EXCLUDED.source_kind, from_line_key = EXCLUDED.from_line_key,"
                "     to_order_line_key = EXCLUDED.to_order_line_key, status = EXCLUDED.status,"
                "     rule_id = EXCLUDED.rule_id, rule_version = EXCLUDED.rule_version,"
                "     evidence_ref = EXCLUDED.evidence_ref, confirmed_by = EXCLUDED.confirmed_by,"
                f"     confirmed_at = EXCLUDED.confirmed_at{where_guard}"
            ),
            {
                **common,
                "sk": str(row["source_kind"]),
                "flk": str(row["from_line_key"]),
                "tolk": str(row["to_order_line_key"]),
            },
        )
    elif link_type == "SETTLES_DOCUMENT":
        session.execute(
            text(
                "INSERT INTO ont_settlement_links"
                " (tenant_id, link_key, settlement_doc_no, settlement_line_no, from_line_key,"
                "  to_doc_type, to_doc_key, to_doc_no, allocated_cents,"
                "  status, rule_id, rule_version, evidence_ref, confirmed_by, confirmed_at)"
                " VALUES (:t, :lk, :sdn, :sln, :flk, :tdt, :tdk, :tdn, :ac,"
                "  :st, :rid, :rv, :ev, :by, CAST(:at AS timestamptz))"
                " ON CONFLICT (tenant_id, link_key) DO UPDATE"
                " SET to_doc_type = EXCLUDED.to_doc_type, to_doc_key = EXCLUDED.to_doc_key,"
                "     to_doc_no = EXCLUDED.to_doc_no, allocated_cents = EXCLUDED.allocated_cents,"
                "     status = EXCLUDED.status, rule_id = EXCLUDED.rule_id,"
                "     rule_version = EXCLUDED.rule_version, evidence_ref = EXCLUDED.evidence_ref,"
                "     confirmed_by = EXCLUDED.confirmed_by,"
                f"     confirmed_at = EXCLUDED.confirmed_at{where_guard}"
            ),
            {
                **common,
                "sdn": str(row["settlement_doc_no"]),
                "sln": str(row["settlement_line_no"]),
                "flk": str(row["from_line_key"]),
                "tdt": str(row["to_doc_type"]),
                "tdk": str(row["to_doc_key"]),
                "tdn": str(row["to_doc_no"]),
                "ac": row.get("allocated_cents"),
            },
        )
    elif link_type == "FEE_FOR_ENTITY":
        session.execute(
            text(
                "INSERT INTO ont_fee_links"
                " (tenant_id, link_key, fee_doc_no, fee_line_no, from_fee_key,"
                "  target_type, target_key, target_ref,"
                "  status, rule_id, rule_version, evidence_ref, confirmed_by, confirmed_at)"
                " VALUES (:t, :lk, :fdn, :fln, :ffk, :tt, :tk, :tr,"
                "  :st, :rid, :rv, :ev, :by, CAST(:at AS timestamptz))"
                " ON CONFLICT (tenant_id, link_key) DO UPDATE"
                " SET target_type = EXCLUDED.target_type, target_key = EXCLUDED.target_key,"
                "     target_ref = EXCLUDED.target_ref, status = EXCLUDED.status,"
                "     rule_id = EXCLUDED.rule_id, rule_version = EXCLUDED.rule_version,"
                "     evidence_ref = EXCLUDED.evidence_ref, confirmed_by = EXCLUDED.confirmed_by,"
                f"     confirmed_at = EXCLUDED.confirmed_at{where_guard}"
            ),
            {
                **common,
                "fdn": str(row["fee_doc_no"]),
                "fln": str(row["fee_line_no"]),
                "ffk": str(row["from_fee_key"]),
                "tt": str(row["target_type"]),
                "tk": str(row["target_key"]),
                "tr": str(row["target_ref"]),
            },
        )
    elif link_type == "PAID_BY_RECEIPT":
        session.execute(
            text(
                "INSERT INTO ont_receipt_links"
                " (tenant_id, link_key, receipt_doc_no, from_receipt_key,"
                "  target_doc_type, target_doc_no, target_doc_key, allocated_cents,"
                "  status, rule_id, rule_version, evidence_ref, confirmed_by, confirmed_at)"
                " VALUES (:t, :lk, :rdn, :frk, :tdt, :tdn, :tdk, :ac,"
                "  :st, :rid, :rv, :ev, :by, CAST(:at AS timestamptz))"
                " ON CONFLICT (tenant_id, link_key) DO UPDATE"
                " SET target_doc_type = EXCLUDED.target_doc_type,"
                "     target_doc_no = EXCLUDED.target_doc_no,"
                "     target_doc_key = EXCLUDED.target_doc_key,"
                "     allocated_cents = EXCLUDED.allocated_cents,"
                "     status = EXCLUDED.status, rule_id = EXCLUDED.rule_id,"
                "     rule_version = EXCLUDED.rule_version, evidence_ref = EXCLUDED.evidence_ref,"
                "     confirmed_by = EXCLUDED.confirmed_by,"
                f"     confirmed_at = EXCLUDED.confirmed_at{where_guard}"
            ),
            {
                **common,
                "rdn": str(row["receipt_doc_no"]),
                "frk": str(row["from_receipt_key"]),
                "tdt": str(row["target_doc_type"]),
                "tdn": str(row["target_doc_no"]),
                "tdk": str(row["target_doc_key"]),
                "ac": int(row["allocated_cents"]),
            },
        )
    elif link_type == "PARTY_OF":
        session.execute(
            text(
                "INSERT INTO ont_party_links"
                " (tenant_id, link_key, subject_type, subject_key, party_key,"
                "  status, rule_id, rule_version, evidence_ref, confirmed_by, confirmed_at)"
                " VALUES (:t, :lk, :sut, :suk, :pk,"
                "  :st, :rid, :rv, :ev, :by, CAST(:at AS timestamptz))"
                " ON CONFLICT (tenant_id, link_key) DO UPDATE"
                " SET party_key = EXCLUDED.party_key, status = EXCLUDED.status,"
                "     rule_id = EXCLUDED.rule_id, rule_version = EXCLUDED.rule_version,"
                "     evidence_ref = EXCLUDED.evidence_ref, confirmed_by = EXCLUDED.confirmed_by,"
                f"     confirmed_at = EXCLUDED.confirmed_at{where_guard}"
            ),
            {
                **common,
                "sut": str(row["subject_type"]),
                "suk": str(row["subject_key"]),
                "pk": str(row["party_key"]),
            },
        )
    elif link_type == "EXTERNAL_ID_OF":
        session.execute(
            text(
                "INSERT INTO ont_external_id_links"
                " (tenant_id, link_key, entity_type, entity_key, external_system, external_id,"
                "  status, rule_id, rule_version, evidence_ref, confirmed_by, confirmed_at)"
                " VALUES (:t, :lk, :et, :ek, :es, :eid,"
                "  :st, :rid, :rv, :ev, :by, CAST(:at AS timestamptz))"
                " ON CONFLICT (tenant_id, link_key) DO UPDATE"
                " SET entity_key = EXCLUDED.entity_key, external_system = EXCLUDED.external_system,"
                "     external_id = EXCLUDED.external_id, status = EXCLUDED.status,"
                "     rule_id = EXCLUDED.rule_id, rule_version = EXCLUDED.rule_version,"
                "     evidence_ref = EXCLUDED.evidence_ref, confirmed_by = EXCLUDED.confirmed_by,"
                f"     confirmed_at = EXCLUDED.confirmed_at{where_guard}"
            ),
            {
                **common,
                "et": str(row["entity_type"]),
                "ek": str(row["entity_key"]),
                "es": str(row["external_system"]),
                "eid": str(row["external_id"]),
            },
        )
    else:
        raise ValueError(f"不支持的关系类型: {link_type}")


def _apply_link_rule(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    rid = str(p["rule_id"])
    lt = str(p["link_type"])
    table = _LINK_TABLES_BY_TYPE.get(lt)
    if table is None:
        raise ValueError(f"不支持的关系类型: {lt}")
    if ev.event_type == "REVOKE_LINK_RULE":
        rv = p.get("rule_version")
        rv_int = int(rv) if rv is not None else None
        session.execute(
            text(
                "UPDATE ont_link_rules"
                " SET status = 'revoked', revoked_by = :by, revoked_reason = :rsn,"
                "     revoked_at = CAST(:at AS timestamptz)"
                " WHERE tenant_id = :t AND rule_id = :rid"
                "   AND (CAST(:rv AS integer) IS NULL OR rule_version = CAST(:rv AS integer))"
            ),
            {
                "t": ev.tenant_id,
                "rid": rid,
                "rv": rv_int,
                "by": ev.actor,
                "rsn": str(p.get("reason") or ""),
                "at": ev.occurred_at,
            },
        )
        session.execute(
            text(
                f"UPDATE {table} SET status = 'revoked'"
                " WHERE tenant_id = :t AND rule_id = :rid"
                "   AND (CAST(:rv AS integer) IS NULL OR rule_version = CAST(:rv AS integer))"
                "   AND status = 'confirmed_by_rule'"
            ),
            {"t": ev.tenant_id, "rid": rid, "rv": rv_int},
        )
        return

    rv_int = int(p.get("rule_version") or 1)
    session.execute(
        text(
            "INSERT INTO ont_link_rules"
            " (tenant_id, rule_id, rule_version, link_type, matcher_kind, rule_spec,"
            "  status, evidence_ref, confirmed_by, confirmed_at)"
            " VALUES (:t, :rid, :rv, :lt, :mk, :spec, 'confirmed', :ev,"
            "  :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, rule_id, rule_version) DO UPDATE"
            " SET link_type = EXCLUDED.link_type, matcher_kind = EXCLUDED.matcher_kind,"
            "     rule_spec = EXCLUDED.rule_spec, status = 'confirmed',"
            "     evidence_ref = EXCLUDED.evidence_ref, confirmed_by = EXCLUDED.confirmed_by,"
            "     confirmed_at = EXCLUDED.confirmed_at"
        ),
        {
            "t": ev.tenant_id,
            "rid": rid,
            "rv": rv_int,
            "lt": lt,
            "mk": str(p["matcher_kind"]),
            "spec": Jsonb(p.get("rule_spec") or {}),
            "ev": ev.evidence_ref,
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )
    for row in p.get("links") or []:
        _upsert_typed_link(
            session,
            ev.tenant_id,
            lt,
            row,
            status="confirmed_by_rule",
            rule_id=rid,
            rule_version=rv_int,
            evidence_ref=ev.evidence_ref,
            actor=ev.actor,
            occurred_at=ev.occurred_at,
            preserve_instance=True,
        )


def _apply_link_instance(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    lt = str(p["link_type"])
    table = _LINK_TABLES_BY_TYPE.get(lt)
    if table is None:
        raise ValueError(f"不支持的关系类型: {lt}")
    if ev.event_type == "REVOKE_LINK_INSTANCE":
        session.execute(
            text(f"UPDATE {table} SET status = 'revoked' WHERE tenant_id = :t AND link_key = :lk"),
            {"t": ev.tenant_id, "lk": str(p["link_key"])},
        )
        return
    _upsert_typed_link(
        session,
        ev.tenant_id,
        lt,
        p,
        status="confirmed_by_instance",
        rule_id=None,
        rule_version=None,
        evidence_ref=ev.evidence_ref,
        actor=ev.actor,
        occurred_at=ev.occurred_at,
        preserve_instance=False,
    )


def _apply_reject_candidate(session: Session, ev: OntologyEvent) -> None:
    p = ev.payload
    session.execute(
        text(
            "INSERT INTO ont_rejected_candidates"
            " (tenant_id, fingerprint, link_type, from_natural_key, to_natural_key,"
            "  match_basis, reason, rejected_by, rejected_at)"
            " VALUES (:t, :fp, :lt, :fnk, :tnk, :mb, :rsn, :by, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, fingerprint) DO UPDATE"
            " SET reason = EXCLUDED.reason, rejected_by = EXCLUDED.rejected_by,"
            "     rejected_at = EXCLUDED.rejected_at"
        ),
        {
            "t": ev.tenant_id,
            "fp": str(p["fingerprint"]),
            "lt": str(p["link_type"]),
            "fnk": str(p["from_natural_key"]),
            "tnk": str(p["to_natural_key"]),
            "mb": str(p.get("match_basis") or ""),
            "rsn": str(p.get("reason") or ""),
            "by": ev.actor,
            "at": ev.occurred_at,
        },
    )


def _recompute_dimension_path_keys(session: Session, tenant_id: str, dim_key: str) -> None:
    """在同一事务内以递归 CTE 原子重算维度树全部节点与后代的 path_keys 与 depth。"""
    session.execute(
        text(
            "WITH RECURSIVE tree AS ("
            "    SELECT tenant_id, node_key, ARRAY[node_key]::TEXT[] AS pkeys, 0 AS d"
            "    FROM ont_dimension_nodes"
            "    WHERE tenant_id = :t AND dim_key = :dk AND parent_node_key IS NULL"
            "    UNION ALL"
            "    SELECT c.tenant_id, c.node_key, t.pkeys || c.node_key, t.d + 1"
            "    FROM ont_dimension_nodes c"
            "    JOIN tree t ON t.tenant_id = c.tenant_id AND t.node_key = c.parent_node_key"
            "    WHERE c.dim_key = :dk AND NOT (c.node_key = ANY(t.pkeys))"
            ")"
            " UPDATE ont_dimension_nodes n"
            " SET path_keys = tree.pkeys, depth = tree.d"
            " FROM tree"
            " WHERE n.tenant_id = tree.tenant_id AND n.node_key = tree.node_key"
        ),
        {"t": tenant_id, "dk": dim_key},
    )


def _apply_rep_scope(session: Session, ev: OntologyEvent) -> None:
    """成对处理管理员显式授/撤业务员门店视野（严禁 now()/随机值）。"""
    p = ev.payload
    pl = str(p.get("product_line_id") or "ALL").strip() or "ALL"
    if ev.event_type == "GRANT_REP_SCOPE":
        cid = int(p["customer_id"])
        rep = str(p["rep_user_id"]).strip()
        if not rep:
            raise ValueError("GRANT_REP_SCOPE 缺少 rep_user_id")
        vf = _normalize_date(p.get("valid_from") or _shanghai_date_from_iso(ev.occurred_at))
        vt = _normalize_date(p.get("valid_to"), default_neg_inf=False)
        # 同客户 × 产品线 × 业务员已有在效 admin_grant 时保持幂等，杜绝连点或重放重复插行
        dup = session.scalar(
            text(
                "SELECT 1 FROM std_assignments"
                " WHERE tenant_id = :t"
                "   AND customer_id = :cid"
                "   AND product_line_id = :pl"
                "   AND rep_user_id = :rep"
                "   AND assignment_source = 'admin_grant'"
                "   AND valid_to IS NULL"
                " LIMIT 1"
            ),
            {"t": ev.tenant_id, "cid": cid, "pl": pl, "rep": rep},
        )
        if dup is not None and vt is None:
            return
        session.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, product_line_id, rep_user_id,"
                "  valid_from, valid_to, assignment_source, import_batch_id, grant_event_id)"
                " VALUES (:t, :cid, :pl, :rep, CAST(:vf AS date), CAST(:vt AS date),"
                "         'admin_grant', NULL, :geid)"
            ),
            {
                "t": ev.tenant_id,
                "cid": cid,
                "pl": pl,
                "rep": rep,
                "vf": vf,
                "vt": vt,
                "geid": ev.event_id,
            },
        )
        return

    # REVOKE_REP_SCOPE：仅闭合 admin_grant 行的 valid_to（不碰 erp_master / legacy_unknown）
    close_date = _normalize_date(p.get("valid_to") or _shanghai_date_from_iso(ev.occurred_at))
    target_geid = str(p["grant_event_id"]).strip() if p.get("grant_event_id") else None
    if target_geid:
        session.execute(
            text(
                "UPDATE std_assignments"
                " SET valid_to = CAST(:vt AS date)"
                " WHERE tenant_id = :t"
                "   AND assignment_source = 'admin_grant'"
                "   AND grant_event_id = :geid"
                "   AND valid_to IS NULL"
            ),
            {"t": ev.tenant_id, "geid": target_geid, "vt": close_date},
        )
    else:
        cid = int(p["customer_id"])
        rep = str(p["rep_user_id"]).strip()
        session.execute(
            text(
                "UPDATE std_assignments"
                " SET valid_to = CAST(:vt AS date)"
                " WHERE tenant_id = :t"
                "   AND assignment_source = 'admin_grant'"
                "   AND customer_id = :cid"
                "   AND rep_user_id = :rep"
                "   AND product_line_id = :pl"
                "   AND valid_to IS NULL"
            ),
            {"t": ev.tenant_id, "cid": cid, "rep": rep, "pl": pl, "vt": close_date},
        )


def _apply_process_exception(session: Session, ev: OntologyEvent) -> None:
    """处理流程白名单新增、到期过期与人工撤销（纯确定性，仅取 occurred_at / event_id）。"""
    p = ev.payload
    eid = str(p.get("exception_id") or f"exc:{ev.event_id}")
    if ev.event_type == "EXPIRE_EXCEPTION":
        session.execute(
            text(
                "UPDATE ont_process_exceptions"
                " SET status = 'expired', updated_at = CAST(:at AS timestamptz)"
                " WHERE tenant_id = :t AND exception_id = :eid AND status = 'active'"
            ),
            {"t": ev.tenant_id, "eid": eid, "at": ev.occurred_at},
        )
        return
    if ev.event_type == "REVOKE_EXCEPTION":
        session.execute(
            text(
                "UPDATE ont_process_exceptions"
                " SET status = 'revoked', updated_at = CAST(:at AS timestamptz)"
                " WHERE tenant_id = :t AND exception_id = :eid"
            ),
            {"t": ev.tenant_id, "eid": eid, "at": ev.occurred_at},
        )
        return

    vf = _normalize_date(p.get("valid_from") or _shanghai_date_from_iso(ev.occurred_at))
    rbd = _normalize_date(p["review_by_date"])
    if vf is None or rbd is None:
        raise ValueError("UPSERT_PROCESS_EXCEPTION 必须提供 valid_from 与 review_by_date")
    session.execute(
        text(
            "INSERT INTO ont_process_exceptions"
            " (exception_id, tenant_id, process_code, scope_type, scope_value,"
            "  reason, valid_from, review_by_date, status, source_event_id, updated_at)"
            " VALUES (:eid, :t, :pc, :st, :sv, :rsn, CAST(:vf AS date), CAST(:rbd AS date),"
            "         'active', :seid, CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, exception_id) DO UPDATE"
            " SET process_code = EXCLUDED.process_code,"
            "     scope_type = EXCLUDED.scope_type,"
            "     scope_value = EXCLUDED.scope_value,"
            "     reason = EXCLUDED.reason,"
            "     valid_from = EXCLUDED.valid_from,"
            "     review_by_date = EXCLUDED.review_by_date,"
            "     status = 'active',"
            "     source_event_id = EXCLUDED.source_event_id,"
            "     updated_at = EXCLUDED.updated_at"
        ),
        {
            "eid": eid,
            "t": ev.tenant_id,
            "pc": str(p["process_code"]).strip(),
            "st": str(p["scope_type"]).strip(),
            "sv": str(p["scope_value"]).strip(),
            "rsn": str(p.get("reason") or "")[:400],
            "vf": vf,
            "rbd": rbd,
            "seid": ev.event_id,
            "at": ev.occurred_at,
        },
    )


def _apply_role_registry(session: Session, ev: OntologyEvent) -> None:
    """单向登记角色本体 YAML 版本、SHA-256 与退役时间。"""
    p = ev.payload
    retired_at = str(p["retired_at"]) if p.get("retired_at") else None
    session.execute(
        text(
            "INSERT INTO ont_role_registry"
            " (tenant_id, role_id, version, yaml_sha256, retired_at, source_event_id, updated_at)"
            " VALUES (:t, :rid, :ver, :sha, CAST(:ret AS timestamptz), :seid,"
            "         CAST(:at AS timestamptz))"
            " ON CONFLICT (tenant_id, role_id) DO UPDATE"
            " SET version = EXCLUDED.version,"
            "     yaml_sha256 = EXCLUDED.yaml_sha256,"
            "     retired_at = EXCLUDED.retired_at,"
            "     source_event_id = EXCLUDED.source_event_id,"
            "     updated_at = EXCLUDED.updated_at"
        ),
        {
            "t": ev.tenant_id,
            "rid": str(p["role_id"]).strip(),
            "ver": str(p["version"]).strip(),
            "sha": str(p["yaml_sha256"]).strip(),
            "ret": retired_at,
            "seid": ev.event_id,
            "at": ev.occurred_at,
        },
    )


def apply_event(session: Session, ev: OntologyEvent) -> None:
    if ev.event_type == "BACKFILL_MARKER":
        return
    if ev.event_type in ("UPSERT_PARTY", "RETIRE_PARTY"):
        _apply_party(session, ev)
    elif ev.event_type in ("CONFIRM_PACK", "RETIRE_PACK"):
        _apply_pack(session, ev)
    elif ev.event_type in ("CONFIRM_SOURCE_SKU_MAP", "RETIRE_SOURCE_SKU_MAP"):
        _apply_source_sku_map(session, ev)
    elif ev.event_type in ("MERGE_ENTITY", "REVOKE_MERGE"):
        _apply_merge(session, ev)
    elif ev.event_type in ("UPSERT_ALIAS", "REJECT_ALIAS"):
        _apply_alias(session, ev)
    elif ev.event_type in (
        "UPSERT_DIMENSION",
        "UPSERT_DIMENSION_NODE",
        "RETIRE_ORG_UNIT",
        "BIND_DIMENSION",
        "REASSIGN_DIMENSION",
    ):
        _apply_dimension(session, ev)
    elif ev.event_type == "SET_ENTITY_ATTR":
        _apply_attr(session, ev)
    elif ev.event_type in ("CONFIRM_LINK_RULE", "REVOKE_LINK_RULE"):
        _apply_link_rule(session, ev)
    elif ev.event_type in ("CONFIRM_LINK_INSTANCE", "REVOKE_LINK_INSTANCE"):
        _apply_link_instance(session, ev)
    elif ev.event_type == "REJECT_CANDIDATE":
        _apply_reject_candidate(session, ev)
    elif ev.event_type in ("GRANT_REP_SCOPE", "REVOKE_REP_SCOPE"):
        _apply_rep_scope(session, ev)
    elif ev.event_type in ("UPSERT_PROCESS_EXCEPTION", "EXPIRE_EXCEPTION", "REVOKE_EXCEPTION"):
        _apply_process_exception(session, ev)
    elif ev.event_type == "UPSERT_ROLE":
        _apply_role_registry(session, ev)
    else:
        _apply_concept_or_scenario(session, ev)


def record_and_apply(
    session: Session, log_path: Path, event: OntologyEvent
) -> OntologyEvent:
    """先验证并落库投影（已升至 0027 时同事务写入 PG ont_events），再镜像追加 events.jsonl。"""
    has_pg_events = bool(
        session.scalar(text("SELECT to_regclass('public.ont_events') IS NOT NULL"))
    )
    written_to_pg = False
    if has_pg_events:
        already = session.scalar(
            text(
                "SELECT 1 FROM ont_events"
                " WHERE tenant_id = :t AND event_id = :eid LIMIT 1"
            ),
            {"t": event.tenant_id, "eid": event.event_id},
        )
        if already is not None:
            # 事件已落库 ont_events：保持严格幂等，不重复投影也不重复追加 JSONL
            return event
        from shangmao.ontology.event_store import append_and_apply_event

        append_and_apply_event(session, event)
        written_to_pg = True

    if not written_to_pg:
        apply_event(session, event)
    append_event(log_path, event)
    return event


def rebuild_projection(
    session: Session,
    tenant_id: str,
    events: list[OntologyEvent],
    *,
    force: bool = False,
) -> int:
    """清空本租户全部 ont_* 投影并按事件顺序重放，保障 100% 确定性重建。

    安全门禁：若 PG `ont_events` 已存在仅在 PG 侧记录的事件（如白名单/授权/员工别名），
    默认拒绝通过旧 `events.jsonl` 反向清空覆盖，请改用 `import-events-to-pg` + `rebuild-pg`。
    """
    if not force:
        try:
            with session.begin_nested():
                has_pg = bool(
                    session.scalar(text("SELECT to_regclass('public.ont_events') IS NOT NULL"))
                )
                if has_pg:
                    file_eids = {ev.event_id for ev in events if ev.tenant_id == tenant_id}
                    pg_rows = session.execute(
                        text(
                            "SELECT event_id, event_type FROM ont_events"
                            " WHERE tenant_id = :t AND event_type <> 'BACKFILL_MARKER'"
                        ),
                        {"t": tenant_id},
                    ).all()
                    pg_only = [str(r[0]) for r in pg_rows if str(r[0]) not in file_eids]
                    if pg_only:
                        raise ValueError(
                            f"安全阻断：PG ont_events 存在 {len(pg_only)} 条未包含在旧 "
                            "events.jsonl 的事件，旧 rebuild 将抹除这些数据。"
                            "请先运行 `smb ontology import-events-to-pg` 合流，再执行 `rebuild-pg`"
                            "（或显式传 --force 强行覆盖）。"
                        )
        except SQLAlchemyError as exc:
            raise RuntimeError(
                "安全阻断：核验 PG ont_events 独有事件时发生数据库异常，"
                f"已中止清空 ont_* 投影表（{type(exc).__name__}）"
            ) from exc
    for table in (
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
    ):
        session.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant_id})
    count = 0
    for ev in events:
        if ev.tenant_id == tenant_id:
            apply_event(session, ev)
            count += 1
    return count


def export_snapshot(session: Session, tenant_id: str, out_dir: Path) -> list[Path]:
    """将当前数据库投影导出为只读 YAML 快照（仅供人审、diff 与备份，不反向同步）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    tables = (
        "ont_parties",
        "ont_canonical_merges",
        "ont_product_packs",
        "ont_product_source_maps",
        "ont_entity_aliases",
        "ont_dimensions",
        "ont_dimension_nodes",
        "ont_entity_dimension_bindings",
        "ont_entity_attributes",
        "ont_concept_params",
        "ont_enabled_scenarios",
        "ont_link_rules",
        "ont_rejected_candidates",
        "ont_fulfillment_links",
        "ont_settlement_links",
        "ont_fee_links",
        "ont_receipt_links",
        "ont_party_links",
        "ont_external_id_links",
    )
    written: list[Path] = []
    for table in tables:
        rows = session.execute(
            text(f"SELECT row_to_json(t) FROM {table} AS t WHERE tenant_id = :t"),
            {"t": tenant_id},
        ).scalars().all()
        clean_rows: list[dict[str, Any]] = [dict(r) for r in rows]
        target = out_dir / f"{table}.yaml"
        target.write_text(
            yaml.safe_dump(
                {"readonly_snapshot": True, "table": table, "rows": clean_rows},
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        written.append(target)
    return written
