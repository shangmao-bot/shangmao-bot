"""V2-WO-05 临期分级处置与清库回收测算引擎（对接 param_registry_v2 `inventory.*`）。

严格遵守 V2.0 规划 §3.4.2 与 AGENTS.md 红线：
1. 按批次判定，不按 SKU 平均效期；残次仓（warehouse_type='damaged'）严格隔离，绝不混入可售清库池；
2. 分档不一刀切：以「剩余保质期占比 <= remaining_ratio_threshold（默认 1/3）」为主，
   以绝对剩余天数三档（默认 <=30 / 31-45 / 46-60 天）为辅；缺总保质期天数时绝不猜测，
   仅按绝对天数分档并显式披露；
3. 去向合规前置：给出清库/分流/退厂建议前，先核查有效 `std_policies` 中的品牌临期退换
   与禁售渠道条款；查无有效条款时必须明示「需确认品牌临期政策」，绝不编造合法渠道；
4. 回收测算严禁编造：仅当客户财务显式签认 `inventory.clearance_discount_assumptions`
   且具备可靠正成本时才测算预计现金回收与预计报废损失，否则只报账面成本货值或箱数；
5. 权限边界：仅 boss / finance / admin 可见成本与回收金额；ops / scm 仅见批次、数量、
   档位与合规条款，严禁泄露单位成本/货值/回收金额；sales 一律拒绝访问；
6. A 级核验闭环：支持从 ERP 特价出库单/退厂单提取 `level_a_erp_verified` 凭据。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.cost_evidence import snapshot_effective_unit_cost_sql

_FINANCE_COST_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
_ALLOWED_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin", "ops", "scm"})
_VALID_TIERS: tuple[str, ...] = (
    "expired",
    "ratio_breach",
    "tier_30d",
    "tier_45d",
    "tier_60d",
)
_SHELF_LIFE_TAG_RE = re.compile(
    r"(?:^|[:=])(?:shelf_life_days|保质期(?:天数)?)[:=\s]*(\d{1,4})(?:天|日|d)?$",
    re.IGNORECASE,
)
_BRAND_TAG_RE = re.compile(r"^(?:brand|品牌)[:=](.+)$", re.IGNORECASE)
_MAX_DISCLOSURES_PER_CAT = 10


def _require_decimal(value: Decimal | int | str, name: str) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ValueError(f"{name} 禁止 float/bool，请使用 Decimal 或 int")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} 不是合法 Decimal: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{name} 不能为 NaN 或 Inf")
    return dec


def _round_cents(value: Decimal) -> int:
    if not value.is_finite():
        raise ValueError(f"金额 Decimal 非有限值: {value!r}")
    with localcontext() as ctx:
        ctx.prec = 28
        return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _parse_positive_unit_cost(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return dec


def _require_rls_context(session: Session, tenant_id: str) -> tuple[str, str, str]:
    t_id = tenant_id.strip() if isinstance(tenant_id, str) else ""
    if not t_id:
        raise ValueError("tenant_id 必须为非空字符串")
    row = session.execute(
        text(
            "SELECT current_setting('app.tenant_id', true),"
            "       current_setting('app.role', true),"
            "       current_setting('app.user_id', true)"
        )
    ).one()
    s_tenant = str(row[0] or "").strip()
    s_role = str(row[1] or "").strip()
    s_user = str(row[2] or "").strip()
    if not s_tenant or not s_role or not s_user:
        raise PermissionError(
            "RLS 会话上下文缺失（app.tenant_id / app.role / app.user_id 均须非空）"
        )
    if s_tenant != t_id:
        raise PermissionError(f"租户上下文不匹配：会话 {s_tenant!r} != 入参 {t_id!r}")
    if s_role not in _ALLOWED_ROLES:
        raise PermissionError(f"当前岗位（{s_role}）无权查看临期分级与清库测算")
    return s_tenant, s_role, s_user


_VALID_EXPIRY_MODES: frozenset[str] = frozenset(
    {"remaining_shelf_life_ratio", "absolute_days_tiers"}
)


@dataclass(frozen=True)
class ExpiryTierRule:
    """临期分档规则（对应 param_registry_v2 `inventory.expiry_tier_rule`）。"""

    remaining_ratio_threshold: Decimal = Decimal("0.3333")
    days_tiers: tuple[int, int, int] = (30, 45, 60)
    mode: str = "remaining_shelf_life_ratio"

    def __post_init__(self) -> None:
        if not isinstance(self.mode, str) or self.mode not in _VALID_EXPIRY_MODES:
            raise ValueError(f"mode 必须是 {sorted(_VALID_EXPIRY_MODES)} 之一，收到 {self.mode!r}")
        ratio = _require_decimal(self.remaining_ratio_threshold, "remaining_ratio_threshold")
        if ratio <= Decimal("0") or ratio >= Decimal("1"):
            raise ValueError("remaining_ratio_threshold 必须位于 (0, 1) 之间")
        if len(self.days_tiers) != 3 or any(
            isinstance(d, bool) or not isinstance(d, int) or d <= 0 for d in self.days_tiers
        ):
            raise ValueError("days_tiers 必须是 3 个正整数，如 (30, 45, 60)")
        d1, d2, d3 = self.days_tiers
        if not (d1 < d2 < d3):
            raise ValueError(f"days_tiers 必须严格递增，收到 {self.days_tiers}")


@dataclass(frozen=True)
class ClearanceDiscountAssumptions:
    """客户财务签认的清库回收折扣假设（对应 `inventory.clearance_discount_assumptions`）。"""

    signoff_owner: str
    evidence_ref: str
    tier_recovery_rates: Mapping[str, Decimal]

    def __post_init__(self) -> None:
        if not isinstance(self.signoff_owner, str) or not self.signoff_owner.strip():
            raise ValueError("clearance_discount_assumptions 必须声明财务签认人 signoff_owner")
        if not isinstance(self.evidence_ref, str) or not self.evidence_ref.strip():
            raise ValueError("clearance_discount_assumptions 必须声明书面签认依据 evidence_ref")
        if not isinstance(self.tier_recovery_rates, Mapping) or not self.tier_recovery_rates:
            raise ValueError("tier_recovery_rates 必须为非空映射")
        validated: dict[str, Decimal] = {}
        for k, v in self.tier_recovery_rates.items():
            key = str(k).strip()
            if key not in _VALID_TIERS:
                raise ValueError(f"未知临期分档键 {key!r}，仅允许 {_VALID_TIERS}")
            rate = _require_decimal(v, f"tier_recovery_rates[{key}]")
            if rate < Decimal("0") or rate > Decimal("1"):
                raise ValueError(f"回收率 {key}={rate} 必须位于 [0, 1] 之间")
            validated[key] = rate
        object.__setattr__(self, "tier_recovery_rates", validated)

    def rate_for(self, tier: str) -> Decimal | None:
        return self.tier_recovery_rates.get(tier)


@dataclass(frozen=True)
class PolicyComplianceResult:
    """品牌临期退换与禁售渠道政策前置核查结果。"""

    policy_status: str  # "policy_verified" | "policy_unconfirmed"
    matched_policy_id: int | None
    matched_policy_name: str | None
    return_to_vendor_allowed: bool | None
    forbidden_channels: tuple[str, ...]
    clearance_guidance: str
    disclosure: str | None


@dataclass(frozen=True)
class ExpiryBatchAssessment:
    """单批次临期评估结果（严禁跨批次平均效期）。"""

    snapshot_id: int
    warehouse_id: int
    warehouse_name: str
    warehouse_type: str
    product_id: int
    sku: str
    product_name: str
    brand: str | None
    expiry_date: date
    remaining_days: int
    shelf_life_days: int | None
    remaining_ratio: Decimal | None
    tier: str  # expired | ratio_breach | tier_30d | tier_45d | tier_60d | damaged_isolated
    classification_basis: str
    on_hand: Decimal
    unit_cost_cents: int | None
    book_cost_cents: int | None
    recovery_estimation_locked: bool
    applied_recovery_rate: Decimal | None
    estimated_recovery_cents: int | None
    estimated_writeoff_loss_cents: int | None
    policy_compliance: PolicyComplianceResult
    suggested_actions: tuple[str, ...]
    evidence_docs: tuple[str, ...]
    disclosures: tuple[str, ...]
    batch_no: str | None = None
    snapshot_date: date | None = None


@dataclass(frozen=True)
class ExpiryClearanceReport:
    """临期分级与清库回收汇总报告。"""

    tenant_id: str
    as_of_date: date
    viewer_role: str
    rule: ExpiryTierRule
    assumptions_signed_off: bool
    assumptions_signoff_owner: str | None
    sellable_near_expiry: tuple[ExpiryBatchAssessment, ...]
    damaged_isolated_batches: tuple[ExpiryBatchAssessment, ...]
    tier_counts: dict[str, int]
    tier_known_book_cost_cents: dict[str, int | None]
    tier_missing_cost_counts: dict[str, int]
    total_known_book_cost_cents: int | None
    total_estimated_recovery_cents: int | None
    total_estimated_writeoff_loss_cents: int | None
    missing_cost_batch_count: int
    missing_expiry_batch_count: int
    missing_shelf_life_batch_count: int
    invisible_master_batch_count: int
    disclosures: tuple[str, ...]


def _extract_shelf_life_and_brand(
    attr_tags: Sequence[str] | None,
    ont_attrs: Mapping[str, tuple[str | None, Decimal | None]],
) -> tuple[int | None, str | None]:
    shelf_life: int | None = None
    brand: str | None = None

    sl_entry = ont_attrs.get("shelf_life_days")
    if sl_entry is not None:
        sl_txt, sl_num = sl_entry
        if sl_num is not None and sl_num > 0:
            shelf_life = int(sl_num)
        elif sl_txt and sl_txt.strip().isdigit() and int(sl_txt.strip()) > 0:
            shelf_life = int(sl_txt.strip())

    br_entry = ont_attrs.get("brand")
    if br_entry is not None and br_entry[0] and br_entry[0].strip():
        brand = br_entry[0].strip()

    for raw_tag in attr_tags or ():
        tag = str(raw_tag).strip()
        if not tag:
            continue
        if shelf_life is None:
            m_sl = _SHELF_LIFE_TAG_RE.search(tag)
            if m_sl:
                val = int(m_sl.group(1))
                if val > 0:
                    shelf_life = val
        if brand is None:
            m_br = _BRAND_TAG_RE.match(tag)
            if m_br and m_br.group(1).strip():
                brand = m_br.group(1).strip()

    return shelf_life, brand


def classify_batch_expiry(
    *,
    remaining_days: int,
    shelf_life_days: int | None,
    rule: ExpiryTierRule,
) -> tuple[str | None, str, Decimal | None]:
    """按「剩余保质期占比为主 + 绝对天数三档为辅」判定临期档位。

    返回 `(tier, classification_basis, remaining_ratio)`；
    非临期健康批次返回 `(None, "healthy", ratio)`。
    """
    d1, d2, d3 = rule.days_tiers
    raw_ratio: Decimal | None = None
    ratio: Decimal | None = None
    if shelf_life_days is not None and shelf_life_days > 0:
        with localcontext() as ctx:
            ctx.prec = 28
            raw_ratio = Decimal(remaining_days) / Decimal(shelf_life_days)
            ratio = raw_ratio.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

    if remaining_days <= 0:
        return "expired", "expired", ratio

    if rule.mode == "absolute_days_tiers":
        if remaining_days <= d1:
            return "tier_30d", "absolute_days_tiers", ratio
        if remaining_days <= d2:
            return "tier_45d", "absolute_days_tiers", ratio
        if remaining_days <= d3:
            return "tier_60d", "absolute_days_tiers", ratio
        return None, "healthy", ratio

    if remaining_days <= d1:
        if raw_ratio is not None and raw_ratio <= rule.remaining_ratio_threshold:
            return "tier_30d", "remaining_shelf_life_ratio_and_days", ratio
        return "tier_30d", "absolute_days_fallback", ratio

    if raw_ratio is not None and raw_ratio <= rule.remaining_ratio_threshold:
        return "ratio_breach", "remaining_shelf_life_ratio", ratio

    if remaining_days <= d2:
        return "tier_45d", "absolute_days_fallback", ratio
    if remaining_days <= d3:
        return "tier_60d", "absolute_days_fallback", ratio

    return None, "healthy", ratio


def _parse_str_list_safe(raw: Any) -> list[str] | None:
    """安全解析字符串或列表，非字符串/列表返回 None（触发合规降级而非静默丢弃）。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        return [p.strip() for p in re.split(r"[,，;；]+", raw) if p.strip()]
    if isinstance(raw, (list, tuple, set, frozenset)):
        out: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                return None
            if item.strip():
                out.append(item.strip())
        return out
    return None


def _match_expiry_policy(
    *,
    sku: str,
    brand: str | None,
    active_policies: Sequence[tuple[int, str, Mapping[str, Any]]],
) -> PolicyComplianceResult:
    """前置核查有效 `std_policies` 临期条款（SKU 专条优先于品牌通条，异常字段 Fail-Closed）。"""
    sku_norm = sku.strip().lower()
    brand_norm = brand.strip().lower() if brand else ""
    ordered = sorted(active_policies, key=lambda x: x[0])

    sku_matches: list[tuple[int, str, Mapping[str, Any]]] = []
    brand_matches: list[tuple[int, str, Mapping[str, Any]]] = []
    corrupt_policies: list[tuple[int, str, str]] = []

    for policy_id, policy_name, details in ordered:
        if not isinstance(details, Mapping):
            continue
        p_type = str(details.get("policy_type") or "").strip().lower()
        has_expiry_keys = any(
            k in details
            for k in (
                "return_to_vendor_allowed",
                "forbidden_channels",
                "expiry_return_days",
                "clearance_guidance",
            )
        )
        if (
            p_type not in ("expiry_policy", "near_expiry", "clearance_policy")
            and not has_expiry_keys
        ):
            continue
        has_skus_key = "skus" in details or "sku" in details
        has_brands_key = "brands" in details or "brand" in details
        skus_raw = details.get("skus") if "skus" in details else details.get("sku")
        brands_raw = details.get("brands") if "brands" in details else details.get("brand")
        skus_list = _parse_str_list_safe(skus_raw) if has_skus_key else []
        brands_list = _parse_str_list_safe(brands_raw) if has_brands_key else []
        if (has_skus_key and skus_raw is not None and skus_list is None) or (
            has_brands_key and brands_raw is not None and brands_list is None
        ):
            corrupt_policies.append((policy_id, policy_name, "skus/brands 字段格式非法"))
            continue
        sku_set = {s.lower() for s in (skus_list or ())}
        brand_set = {b.lower() for b in (brands_list or ())}
        if sku_set and sku_norm in sku_set:
            sku_matches.append((policy_id, policy_name, details))
        elif brand_norm and brand_set and brand_norm in brand_set:
            brand_matches.append((policy_id, policy_name, details))

    # 若存在格式损坏的临期政策（skus/brands 非法），可能本应限制本 SKU，按 Fail-Closed 降级待核
    if corrupt_policies:
        pid, pname, why = corrupt_policies[0]
        return PolicyComplianceResult(
            policy_status="policy_unconfirmed",
            matched_policy_id=pid,
            matched_policy_name=pname,
            return_to_vendor_allowed=None,
            forbidden_channels=(),
            clearance_guidance="存在格式异常的品牌/SKU 临期政策，无法确认是否命中本品，已降级待核",
            disclosure=(
                f"需确认品牌临期政策：政策 #{pid}({pname}) {why}，按 Fail-Closed 拒绝放行清库"
            ),
        )

    # 优先采用最具体层级（SKU 专条 > 品牌通条）；同层级多条匹配时取禁售渠道并集与最严退厂约束
    chosen = sku_matches or brand_matches
    if chosen:
        primary_id, primary_name, primary_details = chosen[0]
        all_forb: list[str] = []
        seen_forb: set[str] = set()
        ret_flags: list[bool] = []
        for pid, pname, det in chosen:
            forb_parsed = _parse_str_list_safe(det.get("forbidden_channels"))
            if (
                "forbidden_channels" in det
                and det.get("forbidden_channels") is not None
                and forb_parsed is None
            ):
                return PolicyComplianceResult(
                    policy_status="policy_unconfirmed",
                    matched_policy_id=pid,
                    matched_policy_name=pname,
                    return_to_vendor_allowed=None,
                    forbidden_channels=(),
                    clearance_guidance="品牌临期政策中禁售渠道字段格式异常，已降级待核",
                    disclosure=(
                        f"需确认品牌临期政策：政策 #{pid}({pname}) "
                        "forbidden_channels 字段类型非法，拒绝按无禁售限制放行"
                    ),
                )
            for ch in forb_parsed or ():
                if ch not in seen_forb:
                    seen_forb.add(ch)
                    all_forb.append(ch)
            ra = det.get("return_to_vendor_allowed")
            if isinstance(ra, bool):
                ret_flags.append(ra)

        ret_allowed: bool | None = all(ret_flags) if ret_flags else None
        forb = tuple(all_forb)
        guidance = str(primary_details.get("clearance_guidance") or "").strip()
        if not guidance:
            parts: list[str] = []
            if ret_allowed is True:
                parts.append("协议允许按条款申请退厂/换货")
            elif ret_allowed is False:
                parts.append("协议不支持临期退厂，需走内部折价/搭赠消化")
            if forb:
                parts.append(f"禁售渠道：{', '.join(forb)}")
            guidance = "；".join(parts) or "已匹配有效品牌临期政策，请按原协议执行"
        return PolicyComplianceResult(
            policy_status="policy_verified",
            matched_policy_id=primary_id,
            matched_policy_name=primary_name,
            return_to_vendor_allowed=ret_allowed,
            forbidden_channels=forb,
            clearance_guidance=guidance,
            disclosure=None,
        )

    return PolicyComplianceResult(
        policy_status="policy_unconfirmed",
        matched_policy_id=None,
        matched_policy_name=None,
        return_to_vendor_allowed=None,
        forbidden_channels=(),
        clearance_guidance="未检索到有效品牌临期退换/禁售渠道条款，请先核实合同再决定去向",
        disclosure="需确认品牌临期政策（未查到有效 std_policies 临期条款，严禁擅自折价跨区甩货）",
    )


def _suggested_actions_for(tier: str, compliance: PolicyComplianceResult) -> tuple[str, ...]:
    if tier == "damaged_isolated":
        return ("已按残次仓隔离，仅走报损/待退厂审批流，严禁流入可售清库池",)
    if tier == "expired":
        return ("立即锁定批次禁止出库，核查品牌退换条款并走报损单/退厂单（A 级核验）",)
    actions: list[str] = []
    if compliance.policy_status != "policy_verified":
        # 未核实品牌政策前，严禁下达定向折价清库指令，必须先完成政策核认
        actions.append(
            "需确认品牌临期政策（核实是否允许退厂/搭赠及禁售渠道限制），未核认前严禁折价清库或跨区甩货"
        )
        if tier in ("tier_45d", "tier_60d"):
            actions.append("纳入效期预警跟踪清单，优先先进先出（FEFO）正常动销并控制新进货")
        return tuple(actions)
    if compliance.return_to_vendor_allowed is True:
        actions.append("优先核对退厂窗口，按协议发起退厂/换货单（A 级核验）")
    if tier in ("ratio_breach", "tier_30d"):
        actions.append("在合规渠道启动定向特价清库或随单搭赠消化，由特价出库单做 A 级自动核验")
    elif tier == "tier_45d":
        actions.append("锁定高频动销门店提前排期分流消化，控制新进货节奏避免二次压库")
    else:
        actions.append("纳入月度效期跟踪清单，优先先进先出（FEFO）发货")
    if compliance.forbidden_channels:
        actions.append(f"严格避开禁售渠道：{', '.join(compliance.forbidden_channels)}")
    return tuple(actions)


def _cap_disclosures(target: list[str], items: Sequence[str], summary_fn: Any) -> None:
    if not items:
        return
    target.extend(items[:_MAX_DISCLOSURES_PER_CAT])
    if len(items) > _MAX_DISCLOSURES_PER_CAT:
        target.append(summary_fn(len(items) - _MAX_DISCLOSURES_PER_CAT, len(items)))


def evaluate_expiry_clearance(
    session: Session,
    tenant_id: str,
    *,
    as_of_date: date,
    rule: ExpiryTierRule | None = None,
    discount_assumptions: ClearanceDiscountAssumptions | None = None,
    sku: str | None = None,
    category: str | None = None,
    warehouse: str | None = None,
) -> ExpiryClearanceReport:
    """在调用者 RLS 会话内按批次评估临期分级、品牌条款合规与清库回收测算。"""
    t_id, viewer_role, _viewer_user = _require_rls_context(session, tenant_id)
    eff_rule = rule or ExpiryTierRule()
    can_see_cost = viewer_role in _FINANCE_COST_ROLES

    # 1) 读取有效品牌临期政策（std_policies）
    policy_rows = session.execute(
        text(
            "SELECT policy_id, name, details FROM std_policies "
            "WHERE tenant_id = :t AND valid_from <= :as_of AND valid_to >= :as_of "
            "ORDER BY policy_id"
        ),
        {"t": t_id, "as_of": as_of_date},
    ).all()
    active_policies: list[tuple[int, str, Mapping[str, Any]]] = [
        (int(pid), str(pname), det if isinstance(det, Mapping) else {})
        for pid, pname, det in policy_rows
    ]

    # 2) 读取本体层商品属性（保质期总天数 / 品牌，若存在）
    ont_rows = session.execute(
        text(
            "SELECT entity_key, attr_key, value_text, value_num "
            "FROM ont_entity_attributes "
            "WHERE tenant_id = :t AND entity_type = 'product' "
            "  AND attr_key IN ('shelf_life_days', 'brand') "
            "  AND valid_from <= :as_of "
            "  AND (valid_to IS NULL OR valid_to >= :as_of)"
        ),
        {"t": t_id, "as_of": as_of_date},
    ).all()
    ont_by_entity: dict[str, dict[str, tuple[str | None, Decimal | None]]] = {}
    for e_key, a_key, v_txt, v_num in ont_rows:
        bucket = ont_by_entity.setdefault(str(e_key).strip(), {})
        bucket[str(a_key).strip()] = (
            None if v_txt is None else str(v_txt),
            None if v_num is None else Decimal(str(v_num)),
        )

    # 3) 读取每个 warehouse×product 最新库存快照（防止已被新快照取代的旧效期行被重算为并发批次）
    # 成本口径复用 0038 快照证据：missing/conflict 一律 NULL，无批次优先账面总值/快照单价，
    # 仅 cost_source IS NULL 才兼容回退产品主档单价；有批次优先批次单价。
    snap_cost_sql = snapshot_effective_unit_cost_sql("s", "p", "lot")
    inv_rows = session.execute(
        text(
            f"""
WITH latest AS (
    SELECT DISTINCT ON (warehouse_id, product_id)
           snapshot_id, snapshot_date, warehouse_id, product_id,
           on_hand, available, expiry_date, expiry_lots,
           book_value_cents, unit_cost_cents, cost_source
    FROM std_inventory_snapshots
    WHERE tenant_id = :t AND snapshot_date <= :as_of
    ORDER BY warehouse_id, product_id, snapshot_date DESC, snapshot_id DESC
)
SELECT s.snapshot_id, s.warehouse_id, s.product_id,
       CASE WHEN s.expiry_lots IS NULL THEN s.on_hand ELSE COALESCE(lot.on_hand, lot.qty) END,
       CASE WHEN s.expiry_lots IS NULL THEN s.expiry_date ELSE lot.expiry_date END,
       w.name AS warehouse_name, w.warehouse_type, w.is_sellable,
       p.sku, p.name AS product_name,
       {snap_cost_sql} AS unit_cost_cents,
       p.attr_tags, s.expiry_date AS earliest,
       s.on_hand AS row_on_hand, s.expiry_lots AS raw_expiry_lots,
       s.available AS row_available,
       CASE
           WHEN s.expiry_lots IS NULL THEN NULL
           ELSE NULLIF(TRIM(COALESCE(lot.batch_no, '')), '')
       END AS batch_no,
       s.snapshot_date
FROM latest s
LEFT JOIN LATERAL (
    SELECT
        CASE WHEN jsonb_typeof(le->'on_hand') = 'number' THEN (le->>'on_hand')::numeric
             WHEN jsonb_typeof(le->'on_hand') = 'string'
                  AND BTRIM(le->>'on_hand') ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$'
             THEN BTRIM(le->>'on_hand')::numeric
             ELSE NULL END AS on_hand,
        CASE WHEN jsonb_typeof(le->'qty') = 'number' THEN (le->>'qty')::numeric
             WHEN jsonb_typeof(le->'qty') = 'string'
                  AND BTRIM(le->>'qty') ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$'
             THEN BTRIM(le->>'qty')::numeric
             ELSE NULL END AS qty,
        CASE WHEN jsonb_typeof(le->'available') = 'number' THEN (le->>'available')::numeric
             WHEN jsonb_typeof(le->'available') = 'string'
                  AND BTRIM(le->>'available') ~ '^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$'
             THEN BTRIM(le->>'available')::numeric
             ELSE NULL END AS available,
        CASE WHEN jsonb_typeof(le->'expiry_date') = 'string'
                  AND BTRIM(le->>'expiry_date') ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}'
             THEN SUBSTRING(BTRIM(le->>'expiry_date') FROM 1 FOR 10)::date
             ELSE NULL END AS expiry_date,
        CASE WHEN jsonb_typeof(le->'unit_cost_cents') = 'number'
                  AND (le->>'unit_cost_cents') ~ '^[+-]?[0-9]+$'
             THEN (le->>'unit_cost_cents')::bigint
             WHEN jsonb_typeof(le->'unit_cost_cents') = 'string'
                  AND BTRIM(le->>'unit_cost_cents') ~ '^[+-]?[0-9]+$'
             THEN BTRIM(le->>'unit_cost_cents')::bigint
             ELSE NULL END AS unit_cost_cents,
        CASE WHEN jsonb_typeof(le->'batch_no') IN ('string', 'number')
             THEN NULLIF(BTRIM(COALESCE(le->>'batch_no', '')), '')
             ELSE NULL END AS batch_no
    FROM jsonb_array_elements(
        CASE WHEN jsonb_typeof(s.expiry_lots) = 'array' THEN s.expiry_lots ELSE '[]'::jsonb END
    ) AS le
) AS lot ON s.expiry_lots IS NOT NULL
LEFT JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id AND w.tenant_id = :t
LEFT JOIN std_products p ON p.product_id = s.product_id AND p.tenant_id = :t
WHERE (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
  AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
  AND (CAST(:wh AS text) IS NULL OR w.name = CAST(:wh AS text))
"""
        ),
        {
            "t": t_id,
            "as_of": as_of_date,
            "sku": sku,
            "cat": category,
            "wh": warehouse,
        },
    ).all()

    sellable_items: list[ExpiryBatchAssessment] = []
    damaged_items: list[ExpiryBatchAssessment] = []
    tier_counts: dict[str, int] = dict.fromkeys((*_VALID_TIERS, "damaged_isolated"), 0)
    tier_known_cost_raw: dict[str, int] = dict.fromkeys((*_VALID_TIERS, "damaged_isolated"), 0)
    tier_missing_cost_counts: dict[str, int] = dict.fromkeys((*_VALID_TIERS, "damaged_isolated"), 0)

    disclosures: list[str] = [
        "按仓库和商品的最新快照逐批核算。未分批建档的历史快照请以仓内实批为准"
    ]
    invisible_discs: list[str] = []
    unsellable_discs: list[str] = []
    missing_expiry_discs: list[str] = []
    missing_cost_discs: list[str] = []
    missing_shelf_life_count = 0
    total_known_book_cost = 0
    total_est_recovery = 0
    total_est_writeoff = 0
    any_recovery_computed = False

    if not can_see_cost:
        disclosures.append(
            f"当前岗位（{viewer_role}）仅展示临期批次、数量、档位与合规条款，已隐藏单位成本与清库回收金额"
        )
    if discount_assumptions is None:
        disclosures.append(
            "未签认 inventory.clearance_discount_assumptions 回收折扣假设："
            "清库回收额与报废损失测算已锁定，仅报账面成本货值或数量（绝不编造回收率）"
        )
    else:
        disclosures.append(
            f"已加载财务签认清库回收假设（签认人：{discount_assumptions.signoff_owner}，"
            f"依据：{discount_assumptions.evidence_ref}）"
        )

    conflicted_snap_ids: set[int] = set()
    reported_conflict_snaps: set[int] = set()
    for pre_row in inv_rows:
        p_snap_id = int(pre_row[0])
        if p_snap_id in conflicted_snap_ids:
            continue
        p_row_oh = Decimal(str(pre_row[13])) if pre_row[13] is not None else None
        p_raw_lots = pre_row[14]
        p_row_av = Decimal(str(pre_row[15])) if pre_row[15] is not None else None
        if (
            (p_row_oh is not None and p_row_oh < 0)
            or (p_row_av is not None and p_row_av < 0)
            or (p_row_oh is not None and p_row_av is not None and p_row_av > p_row_oh)
        ):
            conflicted_snap_ids.add(p_snap_id)
            continue
        if not isinstance(p_raw_lots, list) or not p_raw_lots:
            continue
        lot_sum = Decimal(0)
        lot_lower_sum = Decimal(0)
        lot_max = Decimal(0)
        bad_lot = False
        for l_obj in p_raw_lots:
            if not isinstance(l_obj, dict):
                continue
            r_oh = l_obj.get("on_hand")
            r_qa = l_obj.get("qty")
            r_la = l_obj.get("available")
            d_oh: Decimal | None = None
            d_qa: Decimal | None = None
            d_la: Decimal | None = None
            if r_oh is not None and str(r_oh).strip() != "":
                try:
                    d_oh = Decimal(str(r_oh).strip())
                except Exception:
                    bad_lot = True
                    break
            if r_qa is not None and str(r_qa).strip() != "":
                try:
                    d_qa = Decimal(str(r_qa).strip())
                except Exception:
                    bad_lot = True
                    break
            if r_la is not None and str(r_la).strip() != "":
                try:
                    d_la = Decimal(str(r_la).strip())
                except Exception:
                    bad_lot = True
                    break
            if d_la is not None and d_la < 0:
                bad_lot = True
                break
            if d_oh is not None and d_qa is not None and d_oh != d_qa:
                bad_lot = True
                break
            d_q = d_oh if d_oh is not None else d_qa
            if d_q is not None:
                if d_q < 0 or (d_la is not None and d_la > d_q):
                    bad_lot = True
                    break
                if d_q > 0:
                    lot_sum += d_q
                    lot_lower_sum += d_q
                    if d_q > lot_max:
                        lot_max = d_q
            elif d_la is not None and d_la > 0:
                lot_lower_sum += d_la
        if bad_lot or (
            p_row_oh is not None
            and (lot_sum > p_row_oh or lot_lower_sum > p_row_oh or lot_max > p_row_oh)
        ):
            conflicted_snap_ids.add(p_snap_id)

    for (
        snap_id,
        wh_id,
        prod_id,
        on_hand_raw,
        expiry_dt,
        wh_name,
        wh_type,
        is_sellable,
        sku,
        prod_name,
        cost_raw,
        attr_tags,
        earliest,
        row_on_hand_raw,
        _raw_expiry_lots,
        _row_available_raw,
        lot_batch_no,
        snap_date_raw,
    ) in inv_rows:
        if int(snap_id) in conflicted_snap_ids:
            if int(snap_id) not in reported_conflict_snaps:
                reported_conflict_snaps.add(int(snap_id))
                missing_expiry_discs.append(
                    f"{wh_name}/{sku} 批级数量与整行在手（{row_on_hand_raw}）冲突，"
                    "已冻结临期清库与报损估算，请先实盘对账"
                )
            continue
        if on_hand_raw is None:
            missing_expiry_discs.append(
                f"{wh_name}/{sku} 最早效期 {earliest or expiry_dt}，"
                "缺批次实物数量，临期数量与货值待核"
            )
            continue
        on_hand = Decimal(str(on_hand_raw))
        if on_hand <= 0:
            continue

        wh_label = str(wh_name) if wh_name is not None else f"warehouse#{int(wh_id)}"
        sku_label = str(sku) if sku is not None else f"product#{int(prod_id)}"
        pname_label = str(prod_name) if prod_name is not None else sku_label

        if wh_type is None or is_sellable is None:
            invisible_discs.append(
                f"{wh_label}/{sku_label} 仓库主数据不可见，可售属性与残次隔离未能核验，单列披露"
            )
            continue

        wh_type_str = str(wh_type)
        # 残次仓强制隔离（无论是否填效期，绝不混入可售清库池）
        if wh_type_str == "damaged":
            if expiry_dt is None:
                missing_expiry_discs.append(
                    f"残次仓 {wh_label}/{sku_label} 缺效期日期（数量 {on_hand}），已隔离在残次仓"
                )
                continue
            rem_days = (expiry_dt - as_of_date).days
            unit_cost_dec = _parse_positive_unit_cost(cost_raw)
            raw_cost = _round_cents(unit_cost_dec) if unit_cost_dec is not None else None
            raw_book = _round_cents(on_hand * unit_cost_dec) if unit_cost_dec is not None else None
            if raw_cost is None:
                tier_missing_cost_counts["damaged_isolated"] += 1
            else:
                tier_known_cost_raw["damaged_isolated"] += raw_book or 0
            tier_counts["damaged_isolated"] += 1
            damaged_items.append(
                ExpiryBatchAssessment(
                    snapshot_id=int(snap_id),
                    warehouse_id=int(wh_id),
                    warehouse_name=wh_label,
                    warehouse_type=wh_type_str,
                    product_id=int(prod_id),
                    sku=sku_label,
                    product_name=pname_label,
                    brand=None,
                    expiry_date=expiry_dt,
                    remaining_days=rem_days,
                    shelf_life_days=None,
                    remaining_ratio=None,
                    tier="damaged_isolated",
                    classification_basis="damaged_warehouse_isolated",
                    on_hand=on_hand,
                    unit_cost_cents=raw_cost if can_see_cost else None,
                    book_cost_cents=raw_book if can_see_cost else None,
                    recovery_estimation_locked=True,
                    applied_recovery_rate=None,
                    estimated_recovery_cents=None,
                    estimated_writeoff_loss_cents=None,
                    policy_compliance=PolicyComplianceResult(
                        policy_status="policy_unconfirmed",
                        matched_policy_id=None,
                        matched_policy_name=None,
                        return_to_vendor_allowed=None,
                        forbidden_channels=(),
                        clearance_guidance="残次仓锁定待退/报损批次，不参与可售清库测算",
                        disclosure="残次仓批次已物理隔离",
                    ),
                    suggested_actions=(
                        "已按残次仓隔离，仅走报损/待退厂审批流，严禁流入可售清库池",
                    ),
                    evidence_docs=(f"INV-{int(snap_id)}",),
                    disclosures=("残次仓批次已按 warehouse_type='damaged' 隔离",),
                    batch_no=(str(lot_batch_no).strip() or None) if lot_batch_no else None,
                    snapshot_date=snap_date_raw if isinstance(snap_date_raw, date) else None,
                )
            )
            continue

        if not bool(is_sellable):
            exp_note = (
                f"（效期 {expiry_dt.isoformat()}）" if expiry_dt is not None else "（无效期）"
            )
            unsellable_discs.append(
                f"非可售隔离仓 {wh_label}[{wh_type_str}]/{sku_label} 结存 {on_hand}{exp_note}，"
                "未计入可售临期清库池，已单列披露"
            )
            continue

        if expiry_dt is None:
            if earliest:
                missing_expiry_discs.append(
                    f"{wh_label}/{sku_label} 最早效期 {earliest}，未分配批次的临期数量与货值待核"
                )
                continue
            missing_expiry_discs.append(
                f"可售仓 {wh_label}/{sku_label} 有库存（{on_hand}）但缺效期数据，无法判定临期档位"
            )
            continue

        ont_attrs = ont_by_entity.get(sku_label) or ont_by_entity.get(str(int(prod_id))) or {}
        shelf_life_days, brand = _extract_shelf_life_and_brand(attr_tags, ont_attrs)
        rem_days = (expiry_dt - as_of_date).days
        tier, basis, rem_ratio = classify_batch_expiry(
            remaining_days=rem_days,
            shelf_life_days=shelf_life_days,
            rule=eff_rule,
        )
        if tier is None:
            continue

        batch_discs: list[str] = []
        if shelf_life_days is None:
            missing_shelf_life_count += 1
            batch_discs.append("缺保质期总天数，按绝对剩余天数分档（未猜测总保质期）")

        unit_cost_dec = _parse_positive_unit_cost(cost_raw)
        raw_cost = _round_cents(unit_cost_dec) if unit_cost_dec is not None else None
        raw_book = _round_cents(on_hand * unit_cost_dec) if unit_cost_dec is not None else None
        if raw_cost is None:
            tier_missing_cost_counts[tier] += 1
            missing_cost_discs.append(
                f"{wh_label}/{sku_label}（效期 {expiry_dt}，数量 {on_hand}）"
                "缺有效成本，仅报数量不推算货值与回收额"
            )
            batch_discs.append("缺可靠正成本，仅报库存数量，不推算账面货值与清库回收额")
        else:
            tier_known_cost_raw[tier] += raw_book or 0
            total_known_book_cost += raw_book or 0

        compliance = _match_expiry_policy(
            sku=sku_label, brand=brand, active_policies=active_policies
        )
        if compliance.disclosure:
            batch_discs.append(compliance.disclosure)

        recovery_locked = True
        applied_rate: Decimal | None = None
        est_recovery: int | None = None
        est_writeoff: int | None = None
        if discount_assumptions is not None and raw_book is not None:
            tier_rate = discount_assumptions.rate_for(tier)
            if tier_rate is not None:
                recovery_locked = False
                applied_rate = tier_rate
                est_recovery = _round_cents(Decimal(raw_book) * tier_rate)
                est_writeoff = raw_book - est_recovery
                total_est_recovery += est_recovery
                total_est_writeoff += est_writeoff
                any_recovery_computed = True
            else:
                batch_discs.append(f"财务清库假设未覆盖档位 {tier}，该批次回收额保持锁定")

        tier_counts[tier] += 1
        sellable_items.append(
            ExpiryBatchAssessment(
                snapshot_id=int(snap_id),
                warehouse_id=int(wh_id),
                warehouse_name=wh_label,
                warehouse_type=wh_type_str,
                product_id=int(prod_id),
                sku=sku_label,
                product_name=pname_label,
                brand=brand,
                expiry_date=expiry_dt,
                remaining_days=rem_days,
                shelf_life_days=shelf_life_days,
                remaining_ratio=rem_ratio,
                tier=tier,
                classification_basis=basis,
                on_hand=on_hand,
                unit_cost_cents=raw_cost if can_see_cost else None,
                book_cost_cents=raw_book if can_see_cost else None,
                recovery_estimation_locked=(recovery_locked if can_see_cost else True),
                applied_recovery_rate=applied_rate if can_see_cost else None,
                estimated_recovery_cents=est_recovery if can_see_cost else None,
                estimated_writeoff_loss_cents=est_writeoff if can_see_cost else None,
                policy_compliance=compliance,
                suggested_actions=_suggested_actions_for(tier, compliance),
                evidence_docs=(f"INV-{int(snap_id)}",),
                disclosures=tuple(batch_discs),
                batch_no=(str(lot_batch_no).strip() or None) if lot_batch_no else None,
                snapshot_date=snap_date_raw if isinstance(snap_date_raw, date) else None,
            )
        )

    # 排序：先按紧急档位，再按剩余天数升序；不按成本排序，防对 ops/scm 形成成本排序侧信道
    tier_order = {t: i for i, t in enumerate(_VALID_TIERS)}
    sellable_items.sort(
        key=lambda b: (tier_order.get(b.tier, 99), b.remaining_days, b.sku, b.snapshot_id)
    )
    damaged_items.sort(key=lambda b: (b.remaining_days, b.sku, b.snapshot_id))

    _cap_disclosures(
        disclosures,
        invisible_discs,
        lambda rem, tot: (
            f"另有 {rem} 条库存批次（合计 {tot} 条）仓库主数据不可见，未能核验可售/残次隔离"
        ),
    )
    _cap_disclosures(
        disclosures,
        unsellable_discs,
        lambda rem, tot: (
            f"另有 {rem} 条非残次不可售/虚拟隔离仓批次（合计 {tot} 条）未计入可售清库池"
        ),
    )
    _cap_disclosures(
        disclosures,
        missing_expiry_discs,
        lambda rem, tot: f"另有 {rem} 条有库存批次（合计 {tot} 条）缺效期数据，临期状态无法核验",
    )
    _cap_disclosures(
        disclosures,
        missing_cost_discs,
        lambda rem, tot: (
            f"另有 {rem} 条临期批次（合计 {tot} 条）缺有效成本，仅报数量不推算货值与回收额"
        ),
    )
    if missing_shelf_life_count > 0:
        disclosures.append(
            f"共 {missing_shelf_life_count} 条临期批次缺商品总保质期天数，"
            "已按绝对天数分档并拒绝猜测总保质期"
        )
    if damaged_items:
        disclosures.append(
            f"已按 warehouse_type='damaged' 物理隔离 {len(damaged_items)} 条残次仓批次，"
            "total_known_book_cost_cents 仅汇总可售临期档位，残次仓货值单列于 damaged_isolated"
        )

    tier_known_cost_out: dict[str, int | None] = {
        k: (tier_known_cost_raw[k] if can_see_cost else None)
        for k in (*_VALID_TIERS, "damaged_isolated")
    }
    return ExpiryClearanceReport(
        tenant_id=t_id,
        as_of_date=as_of_date,
        viewer_role=viewer_role,
        rule=eff_rule,
        assumptions_signed_off=discount_assumptions is not None,
        assumptions_signoff_owner=(
            discount_assumptions.signoff_owner if discount_assumptions is not None else None
        ),
        sellable_near_expiry=tuple(sellable_items),
        damaged_isolated_batches=tuple(damaged_items),
        tier_counts=tier_counts,
        tier_known_book_cost_cents=tier_known_cost_out,
        tier_missing_cost_counts=tier_missing_cost_counts,
        total_known_book_cost_cents=total_known_book_cost if can_see_cost else None,
        total_estimated_recovery_cents=(
            total_est_recovery if (can_see_cost and any_recovery_computed) else None
        ),
        total_estimated_writeoff_loss_cents=(
            total_est_writeoff if (can_see_cost and any_recovery_computed) else None
        ),
        missing_cost_batch_count=len(missing_cost_discs),
        missing_expiry_batch_count=len(missing_expiry_discs),
        missing_shelf_life_batch_count=missing_shelf_life_count,
        invisible_master_batch_count=len(invisible_discs),
        disclosures=tuple(disclosures),
    )


def build_expiry_clearance_grade_a_evidence(
    session: Session,
    tenant_id: str,
    *,
    product_id: int,
    since_date: date,
    as_of_date: date,
    batch_expiry_date: date | None = None,
) -> dict[str, Any] | None:
    """检索已确认且未被红冲的临期特价清库出库单，组装符合 0014 的 A 级核验凭据。

    注意：`std_returns` 是客户退回入库单（增加库存而非去库存），严禁误作临期退厂/清库凭据。
    """
    t_id, _role, _user = _require_rls_context(session, tenant_id)
    if isinstance(product_id, bool) or not isinstance(product_id, int) or product_id <= 0:
        raise ValueError("product_id 必须是正整数")
    if since_date > as_of_date:
        raise ValueError("since_date 不能晚于 as_of_date")

    sales_sql = (
        "SELECT DISTINCT o.doc_no "
        "FROM std_sales_orders o "
        "JOIN std_sales_order_lines l ON l.order_id = o.order_id AND l.tenant_id = :t "
        "WHERE o.tenant_id = :t AND COALESCE(o.is_reversal, FALSE) = FALSE "
        "  AND o.order_status = 'confirmed' "
        "  AND NOT EXISTS ("
        "      SELECT 1 FROM std_sales_orders rev "
        "      WHERE rev.tenant_id = :t AND rev.is_reversal = TRUE "
        "        AND rev.order_status = 'confirmed' "
        "        AND rev.original_doc_id = o.order_id"
        "  ) "
        "  AND o.business_date >= :s AND o.business_date <= :e "
        "  AND l.product_id = :pid AND l.trade_qty > 0 "
    )
    near_cut = as_of_date + timedelta(days=90)
    params: dict[str, Any] = {
        "t": t_id,
        "s": since_date,
        "e": as_of_date,
        "pid": product_id,
        "near_cut": near_cut,
    }
    # 无论是否显式指定 batch_expiry_date，都强制要求在 90 天临期窗口内且非免费赠品行
    sales_sql += (
        "  AND COALESCE(l.is_free_gift, FALSE) = FALSE "
        "  AND l.batch_expiry_date IS NOT NULL "
        "  AND l.batch_expiry_date <= :near_cut "
    )
    if batch_expiry_date is not None:
        if batch_expiry_date > near_cut:
            return None
        sales_sql += "  AND l.batch_expiry_date = :exp "
        params["exp"] = batch_expiry_date
    sales_sql += "ORDER BY o.doc_no LIMIT 21"

    raw_docs = sorted({str(r[0]) for r in session.execute(text(sales_sql), params).all()})
    if not raw_docs:
        return None
    truncated = len(raw_docs) > 20
    clearance_docs = raw_docs[:20]

    return {
        "erp_doc_nos": clearance_docs,
        "doc_type": "sales_order",
        "verified_at": as_of_date.isoformat(),
        "confidence_tier": "level_a_erp_verified",
        "clearance_doc_count": len(clearance_docs),
        "truncated": truncated,
    }
