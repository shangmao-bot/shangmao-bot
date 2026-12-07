"""按单据业务日期（business_date）解析商品包装与来源货号映射，并支持旧 catalog 迁移。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ontology.event_log import OntologyEvent, append_event, apply_event
from shangmao.ontology.keys import pack_key, source_sku_key

if TYPE_CHECKING:
    from shangmao.ingest.source_reader import Pack


class PackConflictError(ValueError):
    """旧 catalog 与本体确认映射冲突，或同码箱规矛盾，Fail-Closed 阻断。"""


@dataclass(frozen=True)
class PackResolution:
    resolved: bool
    canonical_sku: str | None = None
    pack_key: str | None = None
    reason_code: str | None = None
    reason_detail: str = ""


def _parse_date(value: str | date) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def resolve_line_sku_and_pack(
    session: Session,
    tenant_id: str,
    *,
    source_system: str,
    source_sku: str,
    trade_unit: str | None,
    base_unit: str | None,
    trade_qty: Decimal | None,
    base_qty: Decimal | None,
    business_date: str | date,
    fallback_catalog: dict[str, dict[str, Pack]] | None = None,
) -> PackResolution:
    """按 business_date 查找确认映射与箱规；若与旧 catalog 冲突则直接 Fail-Closed。"""
    bdate = _parse_date(business_date)
    unit_key = (trade_unit or "").strip()

    rows = session.execute(
        text(
            "SELECT m.canonical_sku, m.pack_key, p.unit_name, p.base_unit, p.units_per_trade"
            " FROM ont_product_source_maps m"
            " JOIN ont_product_packs p ON p.tenant_id = m.tenant_id AND p.pack_key = m.pack_key"
            " WHERE m.tenant_id = :t AND m.source_system = :src AND m.source_sku = :ssku"
            "   AND m.status = 'confirmed' AND p.status = 'confirmed'"
            "   AND (m.source_unit = '' OR m.source_unit = :u)"
            "   AND m.valid_from <= :bd AND (m.valid_to IS NULL OR :bd <= m.valid_to)"
            "   AND p.valid_from <= :bd AND (p.valid_to IS NULL OR :bd <= p.valid_to)"
            " ORDER BY (CASE WHEN m.source_unit = :u THEN 0 ELSE 1 END), m.valid_from DESC"
        ),
        {"t": tenant_id, "src": source_system, "ssku": source_sku, "u": unit_key, "bd": bdate},
    ).all()

    fb_pack: Pack | None = None
    if fallback_catalog and source_sku in fallback_catalog:
        units_map = fallback_catalog[source_sku]
        if unit_key and unit_key in units_map:
            fb_pack = units_map[unit_key]
        elif len(units_map) == 1 and not unit_key:
            fb_pack = next(iter(units_map.values()))

    if rows and fb_pack is not None:
        r0 = rows[0]
        if (str(r0[0]), str(r0[3]), Decimal(str(r0[4]))) != (
            fb_pack.sku,
            fb_pack.base_unit,
            fb_pack.units_per_trade,
        ):
            raise PackConflictError(
                f"货号 {source_sku}/{unit_key} 在旧 catalog 与本体事件日志间箱规冲突，"
                "请先迁移或核对"
            )

    if rows:
        matched = None
        for r in rows:
            if not unit_key or str(r[2]) == unit_key:
                matched = r
                break
        if matched is None:
            return PackResolution(
                False,
                reason_code="PACK_CONFLICT",
                reason_detail=f"货号 {source_sku} 在 {bdate} 缺单位 {unit_key} 确认箱规",
            )
        csku, pk, _u, p_bu, p_upt = (
            str(matched[0]),
            str(matched[1]),
            str(matched[2]),
            str(matched[3]),
            Decimal(str(matched[4])),
        )
        if base_unit and p_bu != base_unit:
            return PackResolution(
                False,
                reason_code="PACK_CONFLICT",
                reason_detail=f"货号 {source_sku} 基础单位 {base_unit} 与确认包装 {p_bu} 不一致",
            )
        if trade_qty is not None and base_qty is not None and trade_qty * p_upt != base_qty:
            return PackResolution(
                False,
                reason_code="PACK_CONFLICT",
                reason_detail=f"货号 {source_sku} 换算 {trade_qty}*{p_upt} != {base_qty}",
            )
        return PackResolution(True, canonical_sku=csku, pack_key=pk)

    if fb_pack is not None:
        if base_unit and fb_pack.base_unit != base_unit:
            return PackResolution(
                False,
                reason_code="PACK_CONFLICT",
                reason_detail=f"货号 {source_sku} 基础单位与旧 catalog 不一致",
            )
        if (
            trade_qty is not None
            and base_qty is not None
            and trade_qty * fb_pack.units_per_trade != base_qty
        ):
            return PackResolution(
                False,
                reason_code="PACK_CONFLICT",
                reason_detail=f"货号 {source_sku} 箱规与基础数量不符",
            )
        return PackResolution(True, canonical_sku=fb_pack.sku, pack_key=None)

    # 若本体映射表中不存在，但 std_products 已有该规范 SKU：
    # 若无包装映射但商品在 std_products 存在且 trade_unit == base_unit 且数量相等，
    # 则继续直接走 std_products。
    other_unit_exists = session.execute(
        text(
            "SELECT 1 FROM ont_product_source_maps"
            " WHERE tenant_id = :t AND source_system = :src AND source_sku = :ssku"
            "   AND status = 'confirmed'"
            "   AND valid_from <= :bd AND (valid_to IS NULL OR :bd <= valid_to)"
            " LIMIT 1"
        ),
        {"t": tenant_id, "src": source_system, "ssku": source_sku, "bd": bdate},
    ).scalar()
    if other_unit_exists:
        return PackResolution(
            False,
            reason_code="PACK_CONFLICT",
            reason_detail=f"货号 {source_sku} 在 {bdate} 缺单位 {unit_key or '空'} 确认箱规",
        )

    prod_exists = session.execute(
        text("SELECT 1 FROM std_products WHERE tenant_id = :t AND sku = :s"),
        {"t": tenant_id, "s": source_sku},
    ).scalar()
    if prod_exists and (
        not unit_key
        or (
            base_unit == unit_key
            and (trade_qty is None or base_qty is None or trade_qty == base_qty)
        )
    ):
        return PackResolution(True, canonical_sku=source_sku)

    return PackResolution(
        False,
        reason_code="UNCONFIRMED_SKU",
        reason_detail=(
            f"来源 {source_system} 货号 {source_sku}（{unit_key or '无单位'}）在 {bdate} 尚未确认"
        ),
    )


def check_catalog_conflicts(
    session: Session, tenant_id: str, source_system: str, catalog: dict[str, dict[str, Pack]]
) -> list[str]:
    """检查旧连接器 catalog 与当前本体投影是否存在冲突（供 lint 与导入核对）。"""
    errors: list[str] = []
    for ssku, units in catalog.items():
        for unit, pack in units.items():
            rows = session.execute(
                text(
                    "SELECT m.canonical_sku, p.base_unit, p.units_per_trade"
                    " FROM ont_product_source_maps m"
                    " JOIN ont_product_packs p"
                    "   ON p.tenant_id = m.tenant_id AND p.pack_key = m.pack_key"
                    " WHERE m.tenant_id = :t AND m.source_system = :src AND m.source_sku = :ssku"
                    "   AND (m.source_unit = '' OR m.source_unit = :u)"
                    "   AND m.status = 'confirmed' AND p.status = 'confirmed'"
                ),
                {"t": tenant_id, "src": source_system, "ssku": ssku, "u": unit},
            ).all()
            for r in rows:
                if (str(r[0]), str(r[1]), Decimal(str(r[2]))) != (
                    pack.sku,
                    pack.base_unit,
                    pack.units_per_trade,
                ):
                    errors.append(
                        f"旧 catalog {ssku}/{unit} -> ({pack.sku}, {pack.units_per_trade}) "
                        f"与本体投影 ({r[0]}, {r[2]}) 冲突"
                    )
    return errors


def migrate_catalog_to_events(
    session: Session,
    mapping_path: Path,
    log_path: Path,
    *,
    tenant_id: str,
    source_system: str,
    actor: str,
) -> dict[str, Any]:
    """将连接器 YAML 中的旧 catalog 一次性迁入 events.jsonl 并物化到 PG。"""
    from shangmao.ingest.source_reader import load_mapping

    mapping = load_mapping(mapping_path)
    migrated_packs = 0
    migrated_maps = 0
    for units in mapping.catalog.values():
        for p in units.values():
            pk = pack_key(p.sku, p.unit, p.base_unit, p.units_per_trade)
            ev_pack = OntologyEvent(
                tenant_id=tenant_id,
                event_type="CONFIRM_PACK",
                actor=actor,
                evidence_ref=f"migrate:{mapping_path.name}:{p.evidence}",
                payload={
                    "pack_key": pk,
                    "canonical_sku": p.sku,
                    "unit_name": p.unit,
                    "base_unit": p.base_unit,
                    "units_per_trade": str(p.units_per_trade),
                    "gtin": p.barcode,
                    "valid_from": "-infinity",
                },
            )
            apply_event(session, ev_pack)
            append_event(log_path, ev_pack)
            migrated_packs += 1

            mk = f"{source_sku_key(source_system, p.source_sku, p.unit)}:-infinity"
            ev_map = OntologyEvent(
                tenant_id=tenant_id,
                event_type="CONFIRM_SOURCE_SKU_MAP",
                actor=actor,
                evidence_ref=f"migrate:{mapping_path.name}:{p.evidence}",
                payload={
                    "map_key": mk,
                    "source_system": source_system,
                    "source_sku": p.source_sku,
                    "source_unit": p.unit,
                    "canonical_sku": p.sku,
                    "pack_key": pk,
                    "valid_from": "-infinity",
                },
            )
            apply_event(session, ev_map)
            append_event(log_path, ev_map)
            migrated_maps += 1
    return {"packs": migrated_packs, "source_maps": migrated_maps}
