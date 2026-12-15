"""沿最短业务链按需取证、跨表可靠标识对齐与只读 PostgreSQL 数据接口复用。

核心工程规则：
1. 按需只读：PostgreSQL 查询强制在调用方 rls_session(..., read_only=True) 内执行，
   并先执行 SHOW transaction_read_only 复核内核只读锁（Fail-Closed）；
2. 跨表可靠标识对应：
   - 门店仅认 canonical_store_key、已确认 ont_external_id_links 或 platform_store_id；
   - 商品规格仅认 (canonical_sku, pack_key)、已确认 ont_product_source_maps 或 gtin；
   - 严禁凭门店名称相似、商品名称相近或时间相近强行合并！
   - 凡无法通过可靠标识对应的记录，一律单列到 unmapped_records，既不强行并入，也不静默丢弃；
3. 严格三态与确定性算账：全部数量/金额/比例用 Decimal 与整数分 cents 计算，NULL 绝不补 0。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.diagnosis.models import (
    AlignedCaseEvidence,
    AlignedMetrics,
    CaseGrain,
    DataAuthenticity,
    EvidenceItem,
    UnmappedRecord,
)


def _to_date(raw: Any) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and raw.strip():
        return date.fromisoformat(raw.strip()[:10])
    return None


def _to_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def _to_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def _to_bool(raw: Any) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in {"true", "1", "yes"}:
            return True
        if low in {"false", "0", "no"}:
            return False
    return None


def _fmt_dec(val: Decimal) -> str:
    s = format(val.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


@dataclass(frozen=True)
class StoreIdentityMapping:
    canonical_store_key: str
    external_system: str
    external_store_id: str
    evidence_ref: str = ""


@dataclass(frozen=True)
class ProductSpecMapping:
    canonical_sku: str
    pack_key: str
    source_system: str
    source_sku: str
    source_unit: str = ""
    gtin: str = ""
    evidence_ref: str = ""


@dataclass(frozen=True)
class IdentityRegistry:
    """已确认的跨系统可靠标识映射表（严禁名称模糊匹配）。"""

    store_mappings: tuple[StoreIdentityMapping, ...] = ()
    product_mappings: tuple[ProductSpecMapping, ...] = ()

    def resolve_store(
        self,
        *,
        store_canonical_key: str | None = None,
        external_system: str | None = None,
        external_store_id: str | None = None,
    ) -> str | None:
        if store_canonical_key and store_canonical_key.strip():
            return store_canonical_key.strip()
        ext_sys = (external_system or "").strip()
        ext_id = (external_store_id or "").strip()
        if not ext_sys or not ext_id:
            return None
        for m in self.store_mappings:
            if m.external_system == ext_sys and m.external_store_id == ext_id:
                return m.canonical_store_key
        return None

    def resolve_product_spec(
        self,
        *,
        canonical_sku: str | None = None,
        pack_key: str | None = None,
        source_system: str | None = None,
        source_sku: str | None = None,
        source_unit: str | None = None,
        gtin: str | None = None,
    ) -> tuple[str, str] | None:
        if canonical_sku and canonical_sku.strip() and pack_key and pack_key.strip():
            return (canonical_sku.strip(), pack_key.strip())
        clean_gtin = (gtin or "").strip()
        if clean_gtin:
            for m in self.product_mappings:
                if m.gtin and m.gtin == clean_gtin:
                    return (m.canonical_sku, m.pack_key)
        sys_clean = (source_system or "").strip()
        sku_clean = (source_sku or "").strip()
        unit_clean = (source_unit or "").strip()
        if sys_clean and sku_clean:
            for m in self.product_mappings:
                if (
                    m.source_system == sys_clean
                    and m.source_sku == sku_clean
                    and (not m.source_unit or not unit_clean or m.source_unit == unit_clean)
                ):
                    return (m.canonical_sku, m.pack_key)
        return None


def parse_identity_registry(raw: Mapping[str, Any] | None) -> IdentityRegistry:
    if not raw:
        return IdentityRegistry()
    stores: list[StoreIdentityMapping] = []
    for item in raw.get("store_mappings") or []:
        if not isinstance(item, Mapping):
            continue
        stores.append(
            StoreIdentityMapping(
                canonical_store_key=str(item.get("canonical_store_key") or "").strip(),
                external_system=str(item.get("external_system") or "").strip(),
                external_store_id=str(item.get("external_store_id") or "").strip(),
                evidence_ref=str(item.get("evidence_ref") or "").strip(),
            )
        )
    products: list[ProductSpecMapping] = []
    for item in raw.get("product_mappings") or []:
        if not isinstance(item, Mapping):
            continue
        products.append(
            ProductSpecMapping(
                canonical_sku=str(item.get("canonical_sku") or "").strip(),
                pack_key=str(item.get("pack_key") or "").strip(),
                source_system=str(item.get("source_system") or "").strip(),
                source_sku=str(item.get("source_sku") or "").strip(),
                source_unit=str(item.get("source_unit") or "").strip(),
                gtin=str(item.get("gtin") or "").strip(),
                evidence_ref=str(item.get("evidence_ref") or "").strip(),
            )
        )
    return IdentityRegistry(store_mappings=tuple(stores), product_mappings=tuple(products))


def _match_record_to_grain(
    row: Mapping[str, Any],
    grain: CaseGrain,
    registry: IdentityRegistry,
    *,
    window_start: date,
    window_end: date,
    require_channel_match: bool = False,
) -> tuple[bool, UnmappedRecord | None]:
    """按可靠标识匹配单条记录；其他已注册实体跳过，缺可靠映射时单列到 UnmappedRecord。"""
    source_table = str(row.get("source_table") or "unknown_source").strip()
    record_id = str(row.get("record_id") or "").strip() or "UNKNOWN_RECORD"
    bdate = _to_date(row.get("business_date"))
    raw_ref = str(row.get("raw_material_ref") or f"{source_table}://{record_id}").strip()

    resolved_store = registry.resolve_store(
        store_canonical_key=row.get("store_canonical_key"),
        external_system=row.get("external_system"),
        external_store_id=row.get("external_store_id"),
    )
    resolved_spec = registry.resolve_product_spec(
        canonical_sku=row.get("canonical_sku"),
        pack_key=row.get("pack_key"),
        source_system=row.get("source_system") or row.get("external_system"),
        source_sku=row.get("source_sku"),
        source_unit=row.get("source_unit"),
        gtin=row.get("gtin"),
    )

    raw_store_ref = str(
        row.get("store_canonical_key")
        or row.get("external_store_id")
        or row.get("raw_store_name")
        or "未知门店标识"
    )
    raw_sku_ref = str(
        row.get("canonical_sku")
        or row.get("source_sku")
        or row.get("gtin")
        or row.get("raw_sku_name")
        or "未知规格标识"
    )

    # 1) 可靠标识缺失：绝不凭店名/品名或时间相近强行合并，单列隔离
    if resolved_store is None or resolved_spec is None:
        if resolved_store is None and resolved_spec is None:
            reason = "missing_store_and_sku_spec_mapping"
        elif resolved_store is None:
            reason = "missing_store_mapping"
        else:
            reason = "missing_sku_spec_mapping"
        return (
            False,
            UnmappedRecord(
                source_table=source_table,
                record_id=record_id,
                business_date=bdate,
                raw_store_ref=raw_store_ref,
                raw_sku_ref=raw_sku_ref,
                reason=reason,
                raw_material_ref=raw_ref,
            ),
        )

    # 2) 已解析为其他门店或其他规格：不属于本案粒度，不误并入也不算映射错误
    if resolved_store != grain.store_canonical_key:
        return False, None
    if resolved_spec != (grain.canonical_sku, grain.pack_key):
        return False, None

    # 3) 渠道粒度校验（如菜单与 POS 需与本案渠道一致；缺渠道记录不得放行混入）
    if require_channel_match:
        rec_channel = str(row.get("channel") or "").strip()
        if not rec_channel:
            return (
                False,
                UnmappedRecord(
                    source_table=source_table,
                    record_id=record_id,
                    business_date=bdate,
                    raw_store_ref=raw_store_ref,
                    raw_sku_ref=raw_sku_ref,
                    reason="missing_channel",
                    raw_material_ref=raw_ref,
                    not_merged_note=(
                        "记录缺少渠道字段，未按门店/规格相近强行并入本案渠道聚合，已单列披露"
                    ),
                ),
            )
        if rec_channel != grain.channel:
            return False, None

    # 4) 时间窗口校验 [window_start, window_end)
    if bdate is None or not (window_start <= bdate < window_end):
        return (
            False,
            UnmappedRecord(
                source_table=source_table,
                record_id=record_id,
                business_date=bdate,
                raw_store_ref=raw_store_ref,
                raw_sku_ref=raw_sku_ref,
                reason="out_of_window",
                raw_material_ref=raw_ref,
                not_merged_note="记录业务日期不在本案观察窗口内，未按时间相近强行合并，已单列披露",
            ),
        )

    return True, None


def align_case_evidence(
    *,
    case_id: str,
    grain: CaseGrain,
    registry: IdentityRegistry,
    observations: Mapping[str, Sequence[Mapping[str, Any]]],
    data_authenticity: DataAuthenticity = "simulated",
    delivery_lookback_days: int = 30,
) -> AlignedCaseEvidence:
    """沿「有货→看得到→点得了→成交」最短业务链做严格标识对齐与确定性算账。"""
    evidence: list[EvidenceItem] = []
    unmapped: list[UnmappedRecord] = []
    disclosures: list[str] = []
    data_gaps: list[str] = []

    if data_authenticity == "simulated":
        disclosures.append(
            "当前为标明模拟数据（simulated）的流程与对照测试，不称作真实业务验收。"
        )
    elif data_authenticity == "erp_only_partial":
        disclosures.append(
            "当前仅接入本企业 ERP 确定性数据，未提供终端陈列/菜单/POS 快照；缺失环节一律标为待核。"
        )

    ev_seq = 0

    def next_ev_id(prefix: str) -> str:
        nonlocal ev_seq
        ev_seq += 1
        return f"EV-{prefix}-{ev_seq:02d}"

    # ── 1) 有货环节：ERP 近期送货签收 + 仓品库存 + 门店陈列/在库快照 ──
    dlv_start = grain.window_start - timedelta(days=max(1, delivery_lookback_days))
    erp_delivered_total: Decimal | None = None
    erp_signed_total: Decimal | None = None
    for row in observations.get("erp_deliveries") or ():
        ok, unm = _match_record_to_grain(
            row, grain, registry, window_start=dlv_start, window_end=grain.window_end
        )
        if unm is not None:
            unmapped.append(unm)
            continue
        if not ok:
            continue
        bdate = _to_date(row.get("business_date"))
        assert bdate is not None
        dlv_qty = _to_decimal(row.get("delivered_qty"))
        sgn_qty = _to_decimal(row.get("signed_qty"))
        unit = str(row.get("unit") or "件").strip()
        if dlv_qty is not None:
            erp_delivered_total = (erp_delivered_total or Decimal("0")) + dlv_qty
        if sgn_qty is not None:
            erp_signed_total = (erp_signed_total or Decimal("0")) + sgn_qty
        qty_txt = _fmt_dec(dlv_qty) if dlv_qty is not None else "待核"
        evidence.append(
            EvidenceItem(
                evidence_id=next_ev_id("DLV"),
                chain_stage="in_stock",
                source_table=str(row.get("source_table") or "std_deliveries"),
                record_id=str(row.get("record_id") or "DLV-UNKNOWN"),
                business_date=bdate,
                raw_material_ref=str(
                    row.get("raw_material_ref") or f"erp://std_deliveries/{row.get('record_id')}"
                ),
                summary=f"ERP 向本门店发货本规格 {qty_txt} {unit}",
                metrics={
                    "delivered_qty": _fmt_dec(dlv_qty) if dlv_qty is not None else None,
                    "signed_qty": _fmt_dec(sgn_qty) if sgn_qty is not None else None,
                    "unit": unit,
                },
            )
        )

    warehouse_available_total: Decimal | None = None
    for row in observations.get("warehouse_inventory") or ():
        # 仓品库存按商品规格匹配（不按门店过滤），窗口内或最近截数日均保留
        resolved_spec = registry.resolve_product_spec(
            canonical_sku=row.get("canonical_sku"),
            pack_key=row.get("pack_key"),
            source_system=row.get("source_system") or row.get("external_system"),
            source_sku=row.get("source_sku"),
            source_unit=row.get("source_unit"),
            gtin=row.get("gtin"),
        )
        if resolved_spec != (grain.canonical_sku, grain.pack_key):
            continue
        bdate = _to_date(row.get("business_date"))
        if bdate is None:
            continue
        avail = _to_decimal(row.get("available_qty"))
        if avail is not None:
            warehouse_available_total = (warehouse_available_total or Decimal("0")) + avail
        avail_txt = _fmt_dec(avail) if avail is not None else "待核"
        evidence.append(
            EvidenceItem(
                evidence_id=next_ev_id("WH"),
                chain_stage="in_stock",
                source_table=str(row.get("source_table") or "std_inventory_snapshots"),
                record_id=str(row.get("record_id") or "INV-UNKNOWN"),
                business_date=bdate,
                raw_material_ref=str(
                    row.get("raw_material_ref")
                    or f"erp://std_inventory_snapshots/{row.get('record_id')}"
                ),
                summary=f"经销商可售仓最新快照结存 {avail_txt}",
                metrics={"warehouse_available_qty": avail_txt},
            )
        )

    store_on_hand_latest: Decimal | None = None
    store_on_hand_date: date | None = None
    display_visible_latest: str | None = None
    display_rows = sorted(
        observations.get("display_inventory") or (),
        key=lambda r: _to_date(r.get("business_date")) or date.min,
    )
    for row in display_rows:
        ok, unm = _match_record_to_grain(
            row,
            grain,
            registry,
            window_start=grain.window_start,
            window_end=grain.window_end,
        )
        if unm is not None:
            unmapped.append(unm)
            continue
        if not ok:
            continue
        bdate = _to_date(row.get("business_date"))
        assert bdate is not None
        oh = _to_decimal(row.get("on_hand_qty"))
        vis_raw = row.get("display_visible")
        vis = str(vis_raw).strip() if isinstance(vis_raw, str) and vis_raw.strip() else None
        if store_on_hand_date is None or bdate > store_on_hand_date:
            store_on_hand_date = bdate
            # 遇到严格更新的日期先清空旧值：最新盘点缺失字段如实置空，同日两条互补记录互不覆盖
            store_on_hand_latest = None
            display_visible_latest = None
        if bdate == store_on_hand_date:
            if oh is not None:
                store_on_hand_latest = oh
            if vis is not None:
                display_visible_latest = vis
        oh_txt = _fmt_dec(oh) if oh is not None else "待核"
        vis_txt = vis or "待核"
        evidence.append(
            EvidenceItem(
                evidence_id=next_ev_id("DISP"),
                chain_stage="in_stock",
                source_table=str(row.get("source_table") or "terminal_display_inventory_snapshot"),
                record_id=str(row.get("record_id") or "DISP-UNKNOWN"),
                business_date=bdate,
                raw_material_ref=str(
                    row.get("raw_material_ref")
                    or f"terminal://display/{row.get('record_id')}"
                ),
                summary=f"门店现场陈列/在库核查：在库 {oh_txt}，陈列可见度 {vis_txt}",
                metrics={
                    "stock_qty": _fmt_dec(oh) if oh is not None else None,
                    "display_visible": vis,
                },
            )
        )

    # ── 2) 点得了环节：菜单上架与可点状态快照 ──
    menu_is_listed: bool | None = None
    menu_orderable: bool | None = None
    menu_status_code: str | None = None
    terminal_price_cents: int | None = None
    peer_price_cents: int | None = None
    menu_latest_date: date | None = None
    for row in observations.get("menu_availability") or ():
        ok, unm = _match_record_to_grain(
            row,
            grain,
            registry,
            window_start=grain.window_start,
            window_end=grain.window_end,
            require_channel_match=True,
        )
        if unm is not None:
            unmapped.append(unm)
            continue
        if not ok:
            continue
        bdate = _to_date(row.get("business_date"))
        assert bdate is not None
        listed = _to_bool(row.get("is_listed"))
        orderable = _to_bool(row.get("is_orderable"))
        status_code = str(row.get("menu_status_code") or "").strip() or None
        t_price = _to_int(row.get("terminal_price_cents"))
        p_price = _to_int(row.get("peer_price_cents"))
        if menu_latest_date is None or bdate >= menu_latest_date:
            menu_latest_date = bdate
            menu_is_listed = listed
            menu_orderable = orderable
            menu_status_code = status_code
            terminal_price_cents = t_price
            peer_price_cents = p_price
        ord_txt = "可点" if orderable is True else ("不可点" if orderable is False else "待核")
        evidence.append(
            EvidenceItem(
                evidence_id=next_ev_id("MENU"),
                chain_stage="orderable",
                source_table=str(row.get("source_table") or "terminal_menu_status_snapshot"),
                record_id=str(row.get("record_id") or "MENU-UNKNOWN"),
                business_date=bdate,
                raw_material_ref=str(
                    row.get("raw_material_ref") or f"terminal://menu/{row.get('record_id')}"
                ),
                summary=f"渠道 {grain.channel} 菜单核查：{ord_txt}（状态 {status_code or '待核'}）",
                metrics={
                    "is_listed": listed,
                    "is_orderable": orderable,
                    "menu_status_code": status_code,
                    "terminal_price_cents": t_price,
                    "peer_price_cents": p_price,
                },
            )
        )

    # ── 3) 成交环节：终端 POS 销量 ──
    pos_sold_total: Decimal | None = None
    pos_sales_cents_total: int | None = None
    peer_baseline_qty: Decimal | None = None
    for row in observations.get("pos_sales") or ():
        ok, unm = _match_record_to_grain(
            row,
            grain,
            registry,
            window_start=grain.window_start,
            window_end=grain.window_end,
            require_channel_match=True,
        )
        if unm is not None:
            unmapped.append(unm)
            continue
        if not ok:
            continue
        bdate = _to_date(row.get("business_date"))
        assert bdate is not None
        sold = _to_decimal(row.get("sold_qty"))
        sales_c = _to_int(row.get("sales_cents"))
        base_q = _to_decimal(row.get("peer_baseline_qty"))
        if sold is not None:
            pos_sold_total = (pos_sold_total or Decimal("0")) + sold
        if sales_c is not None:
            pos_sales_cents_total = (pos_sales_cents_total or 0) + sales_c
        if base_q is not None:
            peer_baseline_qty = base_q
        sold_txt = _fmt_dec(sold) if sold is not None else "待核"
        base_txt = _fmt_dec(base_q) if base_q is not None else "待核"
        evidence.append(
            EvidenceItem(
                evidence_id=next_ev_id("POS"),
                chain_stage="sold",
                source_table=str(row.get("source_table") or "terminal_pos_sales"),
                record_id=str(row.get("record_id") or "POS-UNKNOWN"),
                business_date=bdate,
                raw_material_ref=str(
                    row.get("raw_material_ref") or f"terminal://pos/{row.get('record_id')}"
                ),
                summary=(
                    f"渠道 {grain.channel} 终端 POS 实销 {sold_txt}"
                    f"（同店同品类对照基线 {base_txt}）"
                ),
                metrics={
                    "sales_qty": _fmt_dec(sold) if sold is not None else None,
                    "pos_sales_cents": sales_c,
                    "baseline_sales_qty": _fmt_dec(base_q) if base_q is not None else None,
                },
            )
        )

    # ── 4) 已确认公司现场事实（kb_company_customer_facts） ──
    confirmed_fact_count = 0
    for row in observations.get("confirmed_field_facts") or ():
        ok, unm = _match_record_to_grain(
            row, grain, registry, window_start=dlv_start, window_end=grain.window_end
        )
        if unm is not None:
            unmapped.append(unm)
            continue
        if not ok:
            continue
        bdate = _to_date(row.get("business_date"))
        assert bdate is not None
        confirmed_fact_count += 1
        fact_txt = str(row.get("fact_text") or "").strip()
        evidence.append(
            EvidenceItem(
                evidence_id=next_ev_id("FACT"),
                chain_stage="visible",
                source_table=str(row.get("source_table") or "kb_company_customer_facts"),
                record_id=str(row.get("record_id") or "FACT-UNKNOWN"),
                business_date=bdate,
                raw_material_ref=str(
                    row.get("raw_material_ref")
                    or f"kb://kb_company_customer_facts/{row.get('record_id')}"
                ),
                summary=f"已确认现场事实：{fact_txt}",
                metrics={"fact_kind": str(row.get("fact_kind") or "field_note")},
            )
        )

    # ── 确定性派生指标（严守 NULL != 0） ──
    sell_ratio: Decimal | None = None
    if (
        pos_sold_total is not None
        and peer_baseline_qty is not None
        and peer_baseline_qty > Decimal("0")
    ):
        sell_ratio = (pos_sold_total / peer_baseline_qty).quantize(Decimal("0.0001"))

    price_premium_pct: Decimal | None = None
    if (
        terminal_price_cents is not None
        and peer_price_cents is not None
        and peer_price_cents > 0
    ):
        price_premium_pct = (
            (Decimal(terminal_price_cents - peer_price_cents) * Decimal("100"))
            / Decimal(peer_price_cents)
        ).quantize(Decimal("0.01"))

    # ── 显式披露数据缺口 ──
    if store_on_hand_latest is None and erp_delivered_total is None:
        data_gaps.append("缺少门店货架/冰柜在库与近期 ERP 发货签收证据，无法确认门店是否有货")
    if menu_orderable is None:
        data_gaps.append("缺少已可靠对应到本门店本规格的菜单可点状态快照（menu_orderable=NULL）")
    if pos_sold_total is None:
        data_gaps.append("缺少已可靠对应到本门店本规格的终端 POS 实销记录（pos_sold_qty=NULL）")
    if unmapped:
        data_gaps.append(
            f"存在 {len(unmapped)} 条无法通过可靠标识对应的外部记录，"
            "已单列至 unmapped_records，未强行合并"
        )

    metrics = AlignedMetrics(
        erp_delivered_qty=erp_delivered_total,
        erp_signed_qty=erp_signed_total,
        warehouse_available_qty=warehouse_available_total,
        store_on_hand_qty=store_on_hand_latest,
        display_visible=display_visible_latest,
        menu_is_listed=menu_is_listed,
        menu_orderable=menu_orderable,
        menu_status_code=menu_status_code,
        terminal_price_cents=terminal_price_cents,
        peer_price_cents=peer_price_cents,
        price_premium_pct=price_premium_pct,
        pos_sold_qty=pos_sold_total,
        pos_sales_cents=pos_sales_cents_total,
        peer_baseline_qty=peer_baseline_qty,
        sell_through_vs_baseline_ratio=sell_ratio,
        confirmed_field_fact_count=confirmed_fact_count,
    )

    return AlignedCaseEvidence(
        case_id=case_id,
        grain=grain,
        data_authenticity=data_authenticity,
        metrics=metrics,
        evidence_items=tuple(evidence),
        unmapped_records=tuple(unmapped),
        disclosures=tuple(disclosures),
        data_gaps=tuple(data_gaps),
    )


def _assert_pg_readonly_transaction(session: Session) -> None:
    """强制核验当前 PostgreSQL 会话已处于 transaction_read_only=on（Fail-Closed）。"""
    mode = str(session.execute(text("SHOW transaction_read_only")).scalar() or "").strip().lower()
    if mode != "on":
        raise PermissionError(
            "安全阻断：经营诊断数据库查询必须在 PostgreSQL 只读事务"
            "（transaction_read_only=on）中执行"
        )


def fetch_erp_case_evidence_db(
    session: Session,
    tenant_id: str,
    *,
    case_id: str,
    store_canonical_key: str,
    canonical_sku: str,
    channel: str,
    window_start: date,
    window_end: date,
    pack_key: str | None = None,
    channel_pattern: str = "digital_menu_ordering",
    terminal_observations: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    extra_identity_registry: IdentityRegistry | None = None,
    terminal_data_authenticity: DataAuthenticity | None = None,
    delivery_lookback_days: int = 30,
) -> AlignedCaseEvidence:
    """复用现有 PostgreSQL FORCE RLS 表按需只读拉取本案 ERP 证据，并严格对齐可选终端观测。

    安全红线：
    - 严禁读取 std_products.unit_cost_cents 或 std_sales_order_lines.unit_cost_cents，
      同时适配 smb_staff 与 smb_sales 权限；
    - 严格依赖调用方已绑定的 rls_session(..., read_only=True)，
      sales 角色天然受片区 RLS 约束。
    """
    _assert_pg_readonly_transaction(session)

    # 1) 查询规范门店（v_canonical_customers + 业务员按 std_assignments 强限本人辖区）
    cust_rows = (
        session.execute(
            text(
                """
                SELECT v.customer_id, v.canonical_key, v.name, v.platform_store_id
                FROM v_canonical_customers v
                WHERE v.tenant_id = :t
                  AND (
                      v.canonical_key = :ck
                      OR v.external_code = :ck
                      OR ('cust:' || v.source_system || ':' || COALESCE(v.external_code, '')) = :ck
                  )
                  AND (
                      current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
                      OR EXISTS (
                          SELECT 1 FROM std_assignments a
                          WHERE a.tenant_id = v.tenant_id
                            AND a.customer_id = v.customer_id
                            AND a.rep_user_id = current_setting('app.user_id', true)
                            AND a.valid_to IS NULL
                      )
                  )
                ORDER BY v.customer_id
                """
            ),
            {"t": tenant_id, "ck": store_canonical_key},
        )
        .mappings()
        .all()
    )
    if not cust_rows:
        raise LookupError(
            f"当前岗位权限下未找到门店 {store_canonical_key!r}（不存在或不在本人管辖片区）"
        )

    canonical_store = str(cust_rows[0]["canonical_key"])
    store_name = str(cust_rows[0]["name"])
    customer_ids = [int(r["customer_id"]) for r in cust_rows]

    # 2) 查询规范商品（仅查非成本列，兼容 smb_sales）
    prod_row = (
        session.execute(
            text(
                """
                SELECT product_id, sku, name, base_category
                FROM std_products
                WHERE tenant_id = :t AND sku = :sku
                LIMIT 1
                """
            ),
            {"t": tenant_id, "sku": canonical_sku},
        )
        .mappings()
        .first()
    )
    if prod_row is None:
        raise LookupError(f"未找到规范商品规格 {canonical_sku!r}")

    product_id = int(prod_row["product_id"])
    sku_name = str(prod_row["name"])
    category = str(prod_row["base_category"] or "未分类")

    # 3) 加载包装规格与可靠外部映射（ont_product_packs / source_maps / external_id_links）
    pack_rows = (
        session.execute(
            text(
                """
                SELECT pack_key, unit_name, base_unit, gtin
                FROM ont_product_packs
                WHERE tenant_id = :t
                  AND canonical_sku = :sku
                  AND status = 'confirmed'
                ORDER BY pack_key
                """
            ),
            {"t": tenant_id, "sku": canonical_sku},
        )
        .mappings()
        .all()
    )
    resolved_pack_key = pack_key or (
        str(pack_rows[0]["pack_key"]) if pack_rows else f"pack:{canonical_sku}:base"
    )
    pack_gtins: dict[str, str] = {
        str(r["pack_key"]): str(r["gtin"] or "").strip() for r in pack_rows
    }

    store_maps: list[StoreIdentityMapping] = []
    for r in cust_rows:
        psid = str(r["platform_store_id"] or "").strip()
        if psid:
            store_maps.append(
                StoreIdentityMapping(
                    canonical_store_key=canonical_store,
                    external_system="platform_store",
                    external_store_id=psid,
                    evidence_ref=f"std_customers.platform_store_id:{r['customer_id']}",
                )
            )

    ext_store_rows = (
        session.execute(
            text(
                """
                SELECT link_key, external_system, external_id
                FROM ont_external_id_links
                WHERE tenant_id = :t
                  AND entity_type = 'customer'
                  AND entity_key = :ck
                  AND status IN ('confirmed_by_rule', 'confirmed_by_instance')
                ORDER BY link_key
                """
            ),
            {"t": tenant_id, "ck": canonical_store},
        )
        .mappings()
        .all()
    )
    for r in ext_store_rows:
        store_maps.append(
            StoreIdentityMapping(
                canonical_store_key=canonical_store,
                external_system=str(r["external_system"]),
                external_store_id=str(r["external_id"]),
                evidence_ref=f"ont_external_id_links:{r['link_key']}",
            )
        )

    prod_maps: list[ProductSpecMapping] = []
    for pk, gtin_val in pack_gtins.items():
        if gtin_val:
            prod_maps.append(
                ProductSpecMapping(
                    canonical_sku=canonical_sku,
                    pack_key=pk,
                    source_system="gtin",
                    source_sku=gtin_val,
                    gtin=gtin_val,
                    evidence_ref=f"ont_product_packs:{pk}",
                )
            )

    src_map_rows = (
        session.execute(
            text(
                """
                SELECT map_key, source_system, source_sku, source_unit, pack_key
                FROM ont_product_source_maps
                WHERE tenant_id = :t
                  AND canonical_sku = :sku
                  AND status = 'confirmed'
                ORDER BY map_key
                """
            ),
            {"t": tenant_id, "sku": canonical_sku},
        )
        .mappings()
        .all()
    )
    for r in src_map_rows:
        pk = str(r["pack_key"])
        prod_maps.append(
            ProductSpecMapping(
                canonical_sku=canonical_sku,
                pack_key=pk,
                source_system=str(r["source_system"]),
                source_sku=str(r["source_sku"]),
                source_unit=str(r["source_unit"] or ""),
                gtin=pack_gtins.get(pk, ""),
                evidence_ref=f"ont_product_source_maps:{r['map_key']}",
            )
        )

    ext_prod_rows = (
        session.execute(
            text(
                """
                SELECT link_key, external_system, external_id
                FROM ont_external_id_links
                WHERE tenant_id = :t
                  AND entity_type = 'product'
                  AND entity_key IN (:sku, :sku_nk)
                  AND status IN ('confirmed_by_rule', 'confirmed_by_instance')
                ORDER BY link_key
                """
            ),
            {"t": tenant_id, "sku": canonical_sku, "sku_nk": f"sku:{canonical_sku}"},
        )
        .mappings()
        .all()
    )
    for r in ext_prod_rows:
        prod_maps.append(
            ProductSpecMapping(
                canonical_sku=canonical_sku,
                pack_key=resolved_pack_key,
                source_system=str(r["external_system"]),
                source_sku=str(r["external_id"]),
                evidence_ref=f"ont_external_id_links:{r['link_key']}",
            )
        )

    if extra_identity_registry is not None:
        store_maps.extend(extra_identity_registry.store_mappings)
        prod_maps.extend(extra_identity_registry.product_mappings)

    registry = IdentityRegistry(
        store_mappings=tuple(store_maps),
        product_mappings=tuple(prod_maps),
    )

    # 4) 仅按需查本门店本规格近期 ERP 发货单（std_deliveries + std_delivery_lines）
    dlv_start = window_start - timedelta(days=max(1, delivery_lookback_days))
    dlv_rows = (
        session.execute(
            text(
                """
                SELECT d.doc_no, d.business_date,
                       SUM(CASE WHEN d.is_reversal THEN -dl.base_qty ELSE dl.base_qty END)
                         AS delivered_qty,
                       CASE
                         WHEN BOOL_OR(dl.signed_base_qty IS NULL) THEN NULL
                         ELSE SUM(
                           CASE WHEN d.is_reversal THEN -dl.signed_base_qty
                                ELSE dl.signed_base_qty END
                         )
                       END AS signed_qty
                FROM std_deliveries d
                JOIN std_delivery_lines dl ON dl.delivery_id = d.delivery_id
                JOIN std_sales_orders o ON o.order_id = d.sales_order_id
                WHERE d.tenant_id = :t
                  AND dl.product_id = :pid
                  AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:cids)
                  AND d.business_date >= :d_start
                  AND d.business_date < :d_end
                GROUP BY d.doc_no, d.business_date
                ORDER BY d.business_date DESC, d.doc_no
                LIMIT 20
                """
            ),
            {
                "t": tenant_id,
                "pid": product_id,
                "cids": customer_ids,
                "d_start": dlv_start,
                "d_end": window_end,
            },
        )
        .mappings()
        .all()
    )
    erp_dlv_obs: list[dict[str, Any]] = [
        {
            "source_table": "std_deliveries",
            "record_id": str(r["doc_no"]),
            "business_date": r["business_date"],
            "store_canonical_key": canonical_store,
            "canonical_sku": canonical_sku,
            "pack_key": resolved_pack_key,
            "delivered_qty": str(r["delivered_qty"]),
            "signed_qty": (
                str(r["signed_qty"]) if r["signed_qty"] is not None else None
            ),
            "unit": "基础单位",
            "raw_material_ref": f"erp://std_deliveries/{r['doc_no']}",
        }
        for r in dlv_rows
    ]

    # 若无出库单则回退查询已确认销售订单行作为 B2B 出货辅助凭据（不查成本列）
    if not erp_dlv_obs:
        ord_rows = (
            session.execute(
                text(
                    """
                    SELECT o.doc_no, o.business_date,
                           SUM(CASE WHEN o.is_reversal THEN -l.base_qty ELSE l.base_qty END)
                             AS ordered_qty
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND (o.is_reversal OR NOT EXISTS (
                          SELECT 1 FROM std_sales_orders rv0
                          WHERE rv0.tenant_id = o.tenant_id AND rv0.is_reversal = TRUE
                            AND rv0.order_status = 'confirmed'
                            AND rv0.original_doc_id = o.order_id
                            AND rv0.business_date < :d_end
                            AND NOT EXISTS (
                                SELECT 1 FROM std_sales_order_lines rl0
                                WHERE rl0.order_id = rv0.order_id
                            )
                      ))
                      AND l.product_id = :pid
                      AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:cids)
                      AND o.business_date >= :d_start
                      AND o.business_date < :d_end
                    GROUP BY o.doc_no, o.business_date
                    ORDER BY o.business_date DESC, o.doc_no
                    LIMIT 20
                    """
                ),
                {
                    "t": tenant_id,
                    "pid": product_id,
                    "cids": customer_ids,
                    "d_start": dlv_start,
                    "d_end": window_end,
                },
            )
            .mappings()
            .all()
        )
        erp_dlv_obs.extend(
            {
                "source_table": "std_sales_orders",
                "record_id": str(r["doc_no"]),
                "business_date": r["business_date"],
                "store_canonical_key": canonical_store,
                "canonical_sku": canonical_sku,
                "pack_key": resolved_pack_key,
                "delivered_qty": str(r["ordered_qty"]),
                "signed_qty": None,
                "unit": "基础单位",
                "raw_material_ref": f"erp://std_sales_orders/{r['doc_no']}",
            }
            for r in ord_rows
        )

    # 5) 经销商可售仓最新库存快照（仅查本规格，按截数日最新）
    inv_rows = (
        session.execute(
            text(
                """
                SELECT s.snapshot_id, s.snapshot_date, w.name AS warehouse_name, s.available
                FROM std_inventory_snapshots s
                JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id
                WHERE s.tenant_id = :t
                  AND s.product_id = :pid
                  AND w.is_sellable
                  AND s.snapshot_date <= :d_end
                  AND s.snapshot_date = (
                      SELECT MAX(s2.snapshot_date)
                      FROM std_inventory_snapshots s2
                      WHERE s2.tenant_id = :t
                        AND s2.product_id = :pid
                        AND s2.snapshot_date <= :d_end
                  )
                ORDER BY s.snapshot_id
                LIMIT 10
                """
            ),
            {"t": tenant_id, "pid": product_id, "d_end": window_end},
        )
        .mappings()
        .all()
    )
    wh_inv_obs: list[dict[str, Any]] = [
        {
            "source_table": "std_inventory_snapshots",
            "record_id": f"INV-{r['snapshot_id']}",
            "business_date": r["snapshot_date"],
            "canonical_sku": canonical_sku,
            "pack_key": resolved_pack_key,
            "available_qty": str(r["available"]) if r["available"] is not None else None,
            "raw_material_ref": f"erp://std_inventory_snapshots/{r['snapshot_id']}",
        }
        for r in inv_rows
    ]

    # 6) 仅查本门店本规格已确认公司现场事实（kb_company_customer_facts）
    fact_rows = (
        session.execute(
            text(
                """
                SELECT DISTINCT f.fact_id, f.fact_text, f.fact_kind,
                       (f.created_at AT TIME ZONE 'Asia/Shanghai')::date AS fact_date
                FROM kb_company_customer_facts f
                LEFT JOIN kb_fact_product_tags t
                  ON t.tenant_id = f.tenant_id AND t.fact_id = f.fact_id
                WHERE f.tenant_id = :t
                  AND f.customer_id = ANY(:cids)
                  AND (t.canonical_sku = :sku OR t.canonical_sku IS NULL)
                ORDER BY f.fact_id DESC
                LIMIT 10
                """
            ),
            {"t": tenant_id, "cids": customer_ids, "sku": canonical_sku},
        )
        .mappings()
        .all()
    )
    fact_obs: list[dict[str, Any]] = [
        {
            "source_table": "kb_company_customer_facts",
            "record_id": f"FACT-{r['fact_id']}",
            "business_date": r["fact_date"],
            "store_canonical_key": canonical_store,
            "canonical_sku": canonical_sku,
            "pack_key": resolved_pack_key,
            "fact_text": str(r["fact_text"]),
            "fact_kind": str(r["fact_kind"]),
            "raw_material_ref": f"kb://kb_company_customer_facts/{r['fact_id']}",
        }
        for r in fact_rows
    ]

    merged_obs: dict[str, Sequence[Mapping[str, Any]]] = {
        "erp_deliveries": erp_dlv_obs,
        "warehouse_inventory": wh_inv_obs,
        "display_inventory": list((terminal_observations or {}).get("display_inventory") or ()),
        "menu_availability": list((terminal_observations or {}).get("menu_availability") or ()),
        "pos_sales": list((terminal_observations or {}).get("pos_sales") or ()),
        "confirmed_field_facts": fact_obs,
    }

    has_terminal_obs = bool(
        merged_obs["display_inventory"]
        or merged_obs["menu_availability"]
        or merged_obs["pos_sales"]
    )
    authenticity: DataAuthenticity = terminal_data_authenticity or (
        "erp_plus_terminal_live" if has_terminal_obs else "erp_only_partial"
    )

    grain = CaseGrain(
        store_canonical_key=canonical_store,
        store_display_name=store_name,
        canonical_sku=canonical_sku,
        pack_key=resolved_pack_key,
        sku_display_name=sku_name,
        category=category,
        channel=channel,
        channel_pattern=channel_pattern,
        window_start=window_start,
        window_end=window_end,
    )

    return align_case_evidence(
        case_id=case_id,
        grain=grain,
        registry=registry,
        observations=merged_obs,
        data_authenticity=authenticity,
        delivery_lookback_days=delivery_lookback_days,
    )
