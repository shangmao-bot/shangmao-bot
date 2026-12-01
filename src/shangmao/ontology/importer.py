"""5 类 Excel/CSV 管理表格批导（dimensions / packs / aliases / attributes / parties）。

面向弱模型与普通经办人设计：
- 复用 source_reader.file_rows（支持 UTF-8 / GB18030、分隔符探测、XLSX 前导零文本保留）；
- 支持 2 列线路简表（客户编码, 线路）与标准树/绑定表；
- 任一行校验失败即整表拒收并报精确行号与原因；
- 全部通过后一次性追加写入 events.jsonl 并同步到 PG 投影。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ingest.source_reader import file_rows
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.keys import (
    dim_node_key,
    pack_key,
    party_key,
    product_key,
    source_sku_key,
)

TableKind = Literal["dimensions", "packs", "aliases", "attributes", "parties"]

_ENTITY_TYPE_ALIASES = {
    "customer": "customer",
    "客户": "customer",
    "门店": "customer",
    "product": "product",
    "商品": "product",
    "pack": "pack",
    "包装": "pack",
    "warehouse": "warehouse",
    "仓库": "warehouse",
    "party": "party",
    "厂家": "party",
    "供应商": "party",
    "dimension_node": "dimension_node",
}


def _norm_entity_type(raw: str) -> str:
    val = _ENTITY_TYPE_ALIASES.get(raw.strip().lower()) or _ENTITY_TYPE_ALIASES.get(raw.strip())
    if not val:
        raise ValueError(f"无法识别实体类型: {raw}")
    return val


def _resolve_entity_key_for_table(
    session: Session,
    tenant_id: str,
    entity_type: str,
    code_or_name: str,
    source_system: str,
) -> str:
    val = code_or_name.strip()
    if val.startswith(("cust:", "ccust:", "sku:", "wh:", "party:", "pack:", "dim:")):
        return val
    if entity_type == "customer":
        row = session.execute(
            text(
                "SELECT canonical_key FROM v_canonical_customers"
                " WHERE tenant_id = :t"
                "   AND ((source_system = :src AND external_code = :v)"
                "        OR external_code = :v OR name = :v)"
                " LIMIT 2"
            ),
            {"t": tenant_id, "src": source_system, "v": val},
        ).scalars().all()
        if len(row) == 1:
            return str(row[0])
        if len(row) > 1:
            raise ValueError(f"客户标识 {val} 命中多条记录，请使用唯一客户编码")
        return f"cust:{source_system}:{val}"
    if entity_type == "product":
        return product_key(val)
    if entity_type == "warehouse":
        return f"wh:{source_system}:{val}"
    return val


def _parse_opt_date(raw: str, line_no: int) -> str | None:
    txt = raw.strip()
    if not txt:
        return None
    try:
        date.fromisoformat(txt[:10])
    except ValueError as exc:
        raise ValueError(f"第 {line_no} 行日期格式无效: {txt}") from exc
    return txt[:10]


def import_ontology_table(
    kind: TableKind,
    path: Path,
    log_path: Path,
    session: Session,
    tenant_id: str,
    *,
    actor: str,
    evidence: str,
    source_system: str = "default",
    dim_key: str = "route",
    sheet: str | None = None,
) -> int:
    """校验整张 Excel/CSV 表格并批导进本体事件日志与 PG 投影。"""
    rows = file_rows(path, sheet)
    if len(rows) < 2:
        raise ValueError(f"{path.name} 至少需要表头与 1 行数据")
    header = [h.strip() for h in rows[0]]
    records = [
        (idx, dict(zip(header, [v.strip() for v in vals], strict=False)))
        for idx, vals in enumerate(rows[1:], 2)
        if any(v.strip() for v in vals)
    ]
    if not records:
        raise ValueError(f"{path.name} 没有有效数据行")

    pending_events: list[OntologyEvent] = []

    if kind == "dimensions":
        seen_dims: set[str] = set()
        seen_nodes: set[tuple[str, str]] = set()
        # 兼容 2 列简表：客户编码 / 客户名称 -> 线路
        if set(header) <= {"客户编码", "客户名称", "线路", "生效日期"} and "线路" in header:
            cust_col = "客户编码" if "客户编码" in header else "客户名称"
            pending_events.append(
                OntologyEvent(
                    tenant_id=tenant_id,
                    event_type="UPSERT_DIMENSION",
                    actor=actor,
                    evidence_ref=evidence,
                    payload={
                        "dim_key": dim_key,
                        "name": "业务线路",
                        "target_entity_type": "customer",
                    },
                )
            )
            for line_no, rec in records:
                c_val = rec.get(cust_col, "")
                r_val = rec.get("线路", "")
                if not c_val or not r_val:
                    raise ValueError(f"第 {line_no} 行缺少客户或线路")
                if (dim_key, r_val) not in seen_nodes:
                    seen_nodes.add((dim_key, r_val))
                    pending_events.append(
                        OntologyEvent(
                            tenant_id=tenant_id,
                            event_type="UPSERT_DIMENSION_NODE",
                            actor=actor,
                            evidence_ref=evidence,
                            payload={"dim_key": dim_key, "code": r_val, "name": r_val},
                        )
                    )
                ek = _resolve_entity_key_for_table(
                    session, tenant_id, "customer", c_val, source_system
                )
                vf = _parse_opt_date(rec.get("生效日期", ""), line_no)
                pending_events.append(
                    OntologyEvent(
                        tenant_id=tenant_id,
                        event_type="REASSIGN_DIMENSION" if vf else "BIND_DIMENSION",
                        actor=actor,
                        evidence_ref=evidence,
                        payload={
                            "entity_type": "customer",
                            "entity_key": ek,
                            "dim_key": dim_key,
                            "node_key": dim_node_key(dim_key, r_val),
                            **({"valid_from": vf} if vf else {}),
                        },
                    )
                )
        elif {"维度名", "编码", "名称"} <= set(header):
            for line_no, rec in records:
                dk = rec.get("维度键") or rec.get("维度名", "")
                code = rec.get("编码", "")
                name = rec.get("名称", "")
                if not dk or not code or not name:
                    raise ValueError(f"第 {line_no} 行缺少维度名、编码或名称")
                if dk not in seen_dims:
                    seen_dims.add(dk)
                    tet = _norm_entity_type(rec.get("实体类型", "customer"))
                    pending_events.append(
                        OntologyEvent(
                            tenant_id=tenant_id,
                            event_type="UPSERT_DIMENSION",
                            actor=actor,
                            evidence_ref=evidence,
                            payload={
                                "dim_key": dk,
                                "name": rec.get("维度名", dk),
                                "target_entity_type": tet,
                            },
                        )
                    )
                parent_code = rec.get("上级编码", "")
                pending_events.append(
                    OntologyEvent(
                        tenant_id=tenant_id,
                        event_type="UPSERT_DIMENSION_NODE",
                        actor=actor,
                        evidence_ref=evidence,
                        payload={
                            "dim_key": dk,
                            "code": code,
                            "name": name,
                            **(
                                {"parent_node_key": dim_node_key(dk, parent_code)}
                                if parent_code
                                else {}
                            ),
                        },
                    )
                )
        elif {"维度名", "实体类型", "实体编码", "节点编码"} <= set(header):
            for line_no, rec in records:
                dk = rec.get("维度键") or rec.get("维度名", "")
                et = _norm_entity_type(rec.get("实体类型", ""))
                ecode = rec.get("实体编码", "")
                ncode = rec.get("节点编码", "")
                if not dk or not ecode or not ncode:
                    raise ValueError(f"第 {line_no} 行缺少维度绑定必填列")
                if dk not in seen_dims:
                    seen_dims.add(dk)
                    pending_events.append(
                        OntologyEvent(
                            tenant_id=tenant_id,
                            event_type="UPSERT_DIMENSION",
                            actor=actor,
                            evidence_ref=evidence,
                            payload={
                                "dim_key": dk,
                                "name": rec.get("维度名", dk),
                                "target_entity_type": et,
                            },
                        )
                    )
                if (dk, ncode) not in seen_nodes:
                    seen_nodes.add((dk, ncode))
                    pending_events.append(
                        OntologyEvent(
                            tenant_id=tenant_id,
                            event_type="UPSERT_DIMENSION_NODE",
                            actor=actor,
                            evidence_ref=evidence,
                            payload={
                                "dim_key": dk,
                                "code": ncode,
                                "name": rec.get("节点名称") or ncode,
                            },
                        )
                    )
                ek = _resolve_entity_key_for_table(session, tenant_id, et, ecode, source_system)
                vf = _parse_opt_date(rec.get("生效日期", ""), line_no)
                pending_events.append(
                    OntologyEvent(
                        tenant_id=tenant_id,
                        event_type="REASSIGN_DIMENSION" if vf else "BIND_DIMENSION",
                        actor=actor,
                        evidence_ref=evidence,
                        payload={
                            "entity_type": et,
                            "entity_key": ek,
                            "dim_key": dk,
                            "node_key": dim_node_key(dk, ncode),
                            **({"valid_from": vf} if vf else {}),
                        },
                    )
                )
        else:
            raise ValueError(
                f"{path.name} 表头不支持：需要 (客户编码/客户名称, 线路) 或 "
                "(维度名, 编码, 名称) 或 (维度名, 实体类型, 实体编码, 节点编码)"
            )

    elif kind == "packs":
        required = {"来源货号", "本地SKU", "交易单位", "基础单位", "箱规换算"}
        if not required <= set(header):
            raise ValueError(f"{path.name} 缺必填列: {sorted(required - set(header))}")
        for line_no, rec in records:
            ssku = rec.get("来源货号", "")
            csku = rec.get("本地SKU", "")
            unit = rec.get("交易单位", "")
            bunit = rec.get("基础单位", "")
            ratio_raw = rec.get("箱规换算", "")
            if not ssku or not csku or not unit or not bunit or not ratio_raw:
                raise ValueError(f"第 {line_no} 行存在空必填字段")
            try:
                ratio = Decimal(ratio_raw)
            except InvalidOperation as exc:
                raise ValueError(f"第 {line_no} 行箱规换算不是有效数字: {ratio_raw}") from exc
            if ratio <= 0:
                raise ValueError(f"第 {line_no} 行箱规换算必须大于 0")
            src = rec.get("来源系统") or source_system
            vf = _parse_opt_date(rec.get("生效日期", ""), line_no) or "-infinity"
            vt = _parse_opt_date(rec.get("失效日期", ""), line_no)
            ev_txt = rec.get("依据") or evidence
            pk = pack_key(csku, unit, bunit, ratio)
            pending_events.append(
                OntologyEvent(
                    tenant_id=tenant_id,
                    event_type="CONFIRM_PACK",
                    actor=actor,
                    evidence_ref=ev_txt,
                    payload={
                        "pack_key": pk,
                        "canonical_sku": csku,
                        "unit_name": unit,
                        "base_unit": bunit,
                        "units_per_trade": str(ratio),
                        "gtin": rec.get("条码") or None,
                        "valid_from": vf,
                        "valid_to": vt,
                    },
                )
            )
            pending_events.append(
                OntologyEvent(
                    tenant_id=tenant_id,
                    event_type="CONFIRM_SOURCE_SKU_MAP",
                    actor=actor,
                    evidence_ref=ev_txt,
                    payload={
                        "map_key": f"{source_sku_key(src, ssku, unit)}:{vf}",
                        "source_system": src,
                        "source_sku": ssku,
                        "source_unit": unit,
                        "canonical_sku": csku,
                        "pack_key": pk,
                        "valid_from": vf,
                        "valid_to": vt,
                    },
                )
            )

    elif kind == "aliases":
        required = {"实体类型", "实体编码", "别名"}
        if not required <= set(header):
            raise ValueError(f"{path.name} 缺必填列: {sorted(required - set(header))}")
        for line_no, rec in records:
            et = _norm_entity_type(rec.get("实体类型", ""))
            ecode = rec.get("实体编码", "")
            alias = rec.get("别名", "")
            if not ecode or not alias:
                raise ValueError(f"第 {line_no} 行缺少实体编码或别名")
            scope_raw = rec.get("范围", "company").strip().lower()
            scope = "personal" if scope_raw in ("personal", "个人") else "company"
            ek = _resolve_entity_key_for_table(session, tenant_id, et, ecode, source_system)
            pending_events.append(
                OntologyEvent(
                    tenant_id=tenant_id,
                    event_type="UPSERT_ALIAS",
                    actor=actor,
                    evidence_ref=rec.get("依据") or evidence,
                    payload={
                        "entity_type": et,
                        "entity_key": ek,
                        "alias_text": alias,
                        "scope": scope,
                        "owner_user_id": actor if scope == "personal" else "",
                    },
                )
            )

    elif kind == "attributes":
        required = {"实体类型", "实体编码", "属性名", "属性类型", "属性值"}
        if not required <= set(header):
            raise ValueError(f"{path.name} 缺必填列: {sorted(required - set(header))}")
        for line_no, rec in records:
            et = _norm_entity_type(rec.get("实体类型", ""))
            ecode = rec.get("实体编码", "")
            akey = rec.get("属性名", "")
            vtype = rec.get("属性类型", "").strip().lower()
            raw_val = rec.get("属性值", "")
            if vtype not in ("text", "number", "bool", "date"):
                raise ValueError(f"第 {line_no} 行属性类型必须为 text/number/bool/date")
            val: Any = raw_val
            if vtype == "number":
                try:
                    val = str(Decimal(raw_val))
                except InvalidOperation as exc:
                    raise ValueError(f"第 {line_no} 行数字属性值无效: {raw_val}") from exc
            elif vtype == "bool":
                if raw_val.lower() in ("true", "1", "是"):
                    val = True
                elif raw_val.lower() in ("false", "0", "否"):
                    val = False
                else:
                    raise ValueError(f"第 {line_no} 行布尔属性值无效: {raw_val}")
            elif vtype == "date":
                val = _parse_opt_date(raw_val, line_no)
            vf = _parse_opt_date(rec.get("生效日期", ""), line_no) or "-infinity"
            ek = _resolve_entity_key_for_table(session, tenant_id, et, ecode, source_system)
            pending_events.append(
                OntologyEvent(
                    tenant_id=tenant_id,
                    event_type="SET_ENTITY_ATTR",
                    actor=actor,
                    evidence_ref=rec.get("依据") or evidence,
                    payload={
                        "entity_type": et,
                        "entity_key": ek,
                        "attr_key": akey,
                        "value_type": vtype,
                        "value": val,
                        "valid_from": vf,
                    },
                )
            )

    elif kind == "parties":
        required = {"类型", "编码", "名称"}
        if not required <= set(header):
            raise ValueError(f"{path.name} 缺必填列: {sorted(required - set(header))}")
        kind_map = {
            "manufacturer": "manufacturer",
            "厂家": "manufacturer",
            "supplier": "supplier",
            "供应商": "supplier",
            "platform": "platform",
            "平台": "platform",
            "logistics": "logistics",
            "物流": "logistics",
        }
        for line_no, rec in records:
            pkind = kind_map.get(rec.get("类型", "").strip().lower())
            code = rec.get("编码", "")
            name = rec.get("名称", "")
            if not pkind or not code or not name:
                raise ValueError(f"第 {line_no} 行类型/编码/名称有误")
            pending_events.append(
                OntologyEvent(
                    tenant_id=tenant_id,
                    event_type="UPSERT_PARTY",
                    actor=actor,
                    evidence_ref=rec.get("依据") or evidence,
                    payload={
                        "party_key": party_key(pkind, code),
                        "party_code": code,
                        "name": name,
                        "party_kind": pkind,
                    },
                )
            )

    for ev in pending_events:
        record_and_apply(session, log_path, ev)
    return len(pending_events)
