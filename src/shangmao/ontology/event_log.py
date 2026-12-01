"""单轨本体真相源：自然键追加式事件日志（events.jsonl）与 PostgreSQL 投影器。

原则（V0.2 §5.1）：
1. events.jsonl 是唯一真相源，只追加写入；
2. PG ont_* 表是可随时清空并 rebuild 的物化投影；
3. YAML / CSV 仅作导入输入或只读导出快照，绝不双向同步。
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ontology.keys import dim_node_key, pack_key, party_key, source_sku_key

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
            event = OntologyEvent.model_validate(json.loads(stripped))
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
    ak = str(
        p.get("alias_key")
        or f"{p['entity_type']}:{p['entity_key']}:{scope}:{owner}:{p['alias_text']}"
    )
    status = "rejected" if ev.event_type == "REJECT_ALIAS" else str(p.get("status") or "confirmed")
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
            "et": str(p["entity_type"]),
            "ek": str(p["entity_key"]),
            "txt": str(p["alias_text"]).strip(),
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
        parent = str(p["parent_node_key"]) if p.get("parent_node_key") else None
        depth = _check_dimension_cycle(session, ev.tenant_id, nk, parent)
        session.execute(
            text(
                "INSERT INTO ont_dimension_nodes"
                " (tenant_id, node_key, dim_key, code, name, parent_node_key, depth)"
                " VALUES (:t, :nk, :dk, :code, :name, :parent, :depth)"
                " ON CONFLICT (tenant_id, node_key) DO UPDATE"
                " SET name = EXCLUDED.name, parent_node_key = EXCLUDED.parent_node_key,"
                "     depth = EXCLUDED.depth"
            ),
            {
                "t": ev.tenant_id,
                "nk": nk,
                "dk": str(p["dim_key"]),
                "code": str(p["code"]),
                "name": str(p["name"]),
                "parent": parent,
                "depth": depth,
            },
        )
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
    bk = str(p.get("binding_key") or f"{et}:{ek}:{dk}:{nk}:{vf}")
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


def apply_event(session: Session, ev: OntologyEvent) -> None:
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
    else:
        _apply_concept_or_scenario(session, ev)


def record_and_apply(
    session: Session, log_path: Path, event: OntologyEvent
) -> OntologyEvent:
    """先验证并落库投影，再追加写入 events.jsonl（事务由外层控制）。"""
    apply_event(session, event)
    append_event(log_path, event)
    return event


def rebuild_projection(
    session: Session, tenant_id: str, events: list[OntologyEvent]
) -> int:
    """清空本租户全部 ont_* 投影并按事件顺序重放，保障 100% 确定性重建。"""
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
