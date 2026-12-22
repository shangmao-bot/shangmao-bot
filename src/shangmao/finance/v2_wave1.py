"""V2-WO-02 模块 A：第一波确定性财务原语引擎（Opus 红队全量 P0/P1 加固版）。

四条铁律（对应 00_项目总体规划_V1.2 §7.2 与 06_开发执行规划 V1.2）：
1. 金额一律整数分（int），严禁 float 算钱；日均、ROI 等比例类指标用精确 Decimal。
2. 厂家补贴只能抵扣一次：走成本冲减就绝不再进确认补偿。售价 95 − 账面成本 100
   − 垫付 10 + 补贴 10 = −5 元，无论归属成本冲减、费用补偿、净价开票还是凭证拆分，
   净毛利二恒为 −500 分，绝不虚增到 +500 分；台账写入与审计双层拦截单行及跨行双计。
3. 凭证守恒分毫不差：同凭证各行 voucher_amount_cents 必须一致且 > 0，按每行唯一归属
   分摊后 SUM(allocated) == 票面金额；不可自证全量可见性时输出 indeterminate（绝不假平）。
4. 不编造：无主观季节系数（seasonal_factor_applied 恒 False）、共同 KA 费用（垫付/补偿/冲减）
   全进披露桶绝不硬摊、缺成本或 0 成本占位行绝不按 0 补齐、空窗口/缺基期/跨期红冲绝不假算正 ROI。

所有 DB 入口强制核验 PG 会话 GUC（app.tenant_id / app.role / app.user_id），杜绝无上下文静默空读。
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.finance.fee_ledger import safe_fee_totals
from shangmao.reconcile.cost_evidence import (
    COSTED_SALES_LINES_SQL,
    over_returned_source_lines_sql,
)
from shangmao.reconcile.metrics import return_coverage_for_period

_EVIDENCE_STATUSES: tuple[str, ...] = ("pending", "complete", "expired")
_LIFECYCLE_STATES: tuple[str, ...] = ("declared", "accrued", "reconciled", "settled")
_UNIQUE_OFFSET_TARGETS: tuple[str, ...] = (
    "platform_or_promo_expense",
    "purchase_cost",
    "split_by_voucher_evidence",
)
_INVOICE_DISCOUNT_TYPES: tuple[str, ...] = (
    "prior_discount_pool_redemption",
    "current_order_price_support",
    "mixed_by_policy",
    "source_unverified",
)
_FULL_LEDGER_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
_MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")


# ---------------------------------------------------------------- 校验与上下文工具


def _require_text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")
    return value.strip()


def _require_optional_text(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    return _require_text(value, name)


def _normalize_month_period(period: str) -> str:
    clean = _require_text(period, "period")
    if not _MONTH_RE.fullmatch(clean):
        raise ValueError(f"period 必须为严格 YYYY-MM 格式（如 2026-06），收到 {period!r}")
    return clean


def _require_money(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数分（int），且拒绝 bool")
    if value < 0:
        raise ValueError(f"{name} 必须是非负整数分")
    return value


def _require_optional_money(value: int | None, name: str) -> int | None:
    if value is None:
        return None
    return _require_money(value, name)


def _require_signed_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是 int（拒绝 bool）")
    return value


def _require_choice(value: str, choices: tuple[str, ...], name: str) -> str:
    clean = _require_text(value, name)
    if clean not in choices:
        raise ValueError(f"{name} 必须是 {choices} 之一，收到 {value!r}")
    return clean


def _require_finite_decimal(value: Decimal | int | str, name: str) -> Decimal:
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
    """Decimal 精确值转整数分（HALF_UP），先校验有限性，绝不走 float。"""
    if not value.is_finite():
        raise ValueError(f"金额 Decimal 非有限值: {value!r}")
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _resolve_period_window(spec: str | tuple[str, str]) -> tuple[date, date]:
    """期间解析："YYYY-MM"（整月）或 "YYYY-MM-DD"（单日）或 (start, end) 日期元组。"""
    if isinstance(spec, tuple):
        if len(spec) != 2:
            raise ValueError("期间元组必须是 (start, end) 两个元素")
        start = date.fromisoformat(spec[0])
        end = date.fromisoformat(spec[1])
        if start > end:
            raise ValueError(f"期间起止倒置: {spec}")
        return start, end
    clean = _require_text(spec, "period")
    if ".." in clean:
        left, right = clean.split("..", 1)
        return _resolve_period_window((left, right))
    if _MONTH_RE.fullmatch(clean):
        year, month = int(clean[:4]), int(clean[5:7])
        return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    parsed = date.fromisoformat(clean)
    return parsed, parsed


def _require_rls_context(session: Session, tenant_id: str) -> tuple[str, str, str]:
    """核验 PG 会话 GUC（app.tenant_id / app.role / app.user_id）与入参租户一致且非空。"""
    t_id = _require_text(tenant_id, "tenant_id")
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
    return s_tenant, s_role, s_user


# ---------------------------------------------------------------- 1) 台账写入（带双计门禁）


def upsert_v2_fee_entry(
    session: Session,
    tenant_id: str,
    period: str,
    counterparty: str,
    item_name: str,
    *,
    receivable_cents: int = 0,
    received_cents: int = 0,
    confirmed_comp_cents: int = 0,
    advanced_cents: int = 0,
    cost_offset_cents: int = 0,
    due_date: str | None = None,
    owner_dept: str | None = None,
    evidence_status: str = "pending",
    voucher_no: str | None = None,
    voucher_amount_cents: int | None = None,
    unique_offset_target: str | None = None,
    lifecycle_state: str = "declared",
    campaign_id: str | None = None,
    invoice_discount_type: str = "source_unverified",
    is_shared_ka_fee: bool = False,
    subsidy_already_in_book_cost: bool | None = None,
    preserve_extensions: bool = False,
    create_only: bool = False,
) -> int:
    """写入/更新一条 V2 费用台账，返回 entry_id；写入门禁直接拦截结构性双计组合。"""
    t_id, _role, _user = _require_rls_context(session, tenant_id)
    norm_period = _normalize_month_period(period)
    cp = _require_text(counterparty, "counterparty")
    item = _require_text(item_name, "item_name")
    _require_money(receivable_cents, "receivable_cents")
    _require_money(received_cents, "received_cents")
    _require_money(confirmed_comp_cents, "confirmed_comp_cents")
    _require_money(advanced_cents, "advanced_cents")
    _require_money(cost_offset_cents, "cost_offset_cents")
    _require_optional_money(voucher_amount_cents, "voucher_amount_cents")
    ev_st = _require_choice(evidence_status, _EVIDENCE_STATUSES, "evidence_status")
    lc_st = _require_choice(lifecycle_state, _LIFECYCLE_STATES, "lifecycle_state")
    idt = _require_choice(invoice_discount_type, _INVOICE_DISCOUNT_TYPES, "invoice_discount_type")
    vno = _require_optional_text(voucher_no, "voucher_no")
    odept = _require_optional_text(owner_dept, "owner_dept")
    cid = _require_optional_text(campaign_id, "campaign_id")

    if due_date is not None:
        due_clean = _require_text(due_date, "due_date")
        try:
            date.fromisoformat(due_clean)
        except ValueError as exc:
            raise ValueError(f"due_date 必须是 ISO 日期: {due_date!r}") from exc
    else:
        due_clean = None

    target: str | None = None
    if unique_offset_target is not None:
        target = _require_choice(
            unique_offset_target, _UNIQUE_OFFSET_TARGETS, "unique_offset_target"
        )
    if not isinstance(is_shared_ka_fee, bool):
        raise ValueError("is_shared_ka_fee 必须是 bool")
    if subsidy_already_in_book_cost is not None and not isinstance(
        subsidy_already_in_book_cost, bool
    ):
        raise ValueError("subsidy_already_in_book_cost 必须是 bool 或 None")
    sibc_explicit = subsidy_already_in_book_cost is not None
    sibc_val = bool(subsidy_already_in_book_cost) if sibc_explicit else False
    keep_sibc = preserve_extensions and not sibc_explicit

    # 写入门禁：结构性双计与残缺凭证直接拒绝，让脏账进不来（Opus P1）
    if target == "purchase_cost" and confirmed_comp_cents > 0:
        raise ValueError(
            "唯一归属为 purchase_cost 时禁止填写 confirmed_comp_cents > 0（严防补贴双计）"
        )
    if target == "platform_or_promo_expense" and cost_offset_cents > 0:
        raise ValueError(
            "唯一归属为 platform_or_promo_expense 时禁止填写 cost_offset_cents > 0（严防补贴双计）"
        )
    if sibc_val and confirmed_comp_cents > 0:
        raise ValueError(
            "subsidy_already_in_book_cost=True（净价开票已冲成本）"
            "时禁止填写 confirmed_comp_cents > 0"
        )
    if sibc_val and target == "split_by_voucher_evidence":
        raise ValueError(
            "subsidy_already_in_book_cost=True 与 split_by_voucher_evidence 互斥"
        )
    if vno is not None and (voucher_amount_cents is None or voucher_amount_cents <= 0):
        raise ValueError("填写 voucher_no 时必须提供正整数 voucher_amount_cents > 0")
    if vno is None and voucher_amount_cents is not None:
        raise ValueError("填写 voucher_amount_cents 时必须同时提供 voucher_no")
    if target == "split_by_voucher_evidence":
        if vno is None or voucher_amount_cents is None or voucher_amount_cents <= 0:
            raise ValueError(
                "split_by_voucher_evidence 必须提供有效 voucher_no 与正整数 voucher_amount_cents"
            )
        if confirmed_comp_cents + cost_offset_cents > voucher_amount_cents:
            raise ValueError(
                f"split_by_voucher_evidence 单行合计 {confirmed_comp_cents + cost_offset_cents}"
                f" 超过票面金额 {voucher_amount_cents}"
            )

    if keep_sibc and (confirmed_comp_cents > 0 or target == "split_by_voucher_evidence"):
        existing_sibc = session.execute(
            text(
                "SELECT subsidy_already_in_book_cost FROM fin_fee_ledger"
                " WHERE tenant_id = :t AND period = :p"
                "   AND counterparty = :cp AND item_name = :it"
                " FOR UPDATE"
            ),
            {"t": t_id, "p": norm_period, "cp": cp, "it": item},
        ).scalar()
        if bool(existing_sibc):
            if confirmed_comp_cents > 0:
                raise ValueError(
                    "原台账 subsidy_already_in_book_cost=True（净价开票已冲成本），"
                    "本次不可写入 confirmed_comp_cents > 0（严防补贴双计）"
                )
            raise ValueError(
                "原台账 subsidy_already_in_book_cost=True（净价开票已冲成本），"
                "与 split_by_voucher_evidence 互斥"
            )

    row_id = session.execute(
        text(
            "INSERT INTO fin_fee_ledger"
            " (tenant_id, period, counterparty, item_name, receivable_cents, received_cents,"
            "  confirmed_comp_cents, advanced_cents, cost_offset_cents, due_date, owner_dept,"
            "  evidence_status, voucher_no, voucher_amount_cents, unique_offset_target,"
            "  lifecycle_state, campaign_id, invoice_discount_type, is_shared_ka_fee,"
            "  subsidy_already_in_book_cost)"
            " VALUES (:t, :p, :cp, :it, :r, :rc, :cc, :ad, :co, :dd, :od, :es, :vn, :va,"
            "         :uot, :ls, :cid, :idt, :ikf, :sibc)"
            " ON CONFLICT (tenant_id, period, counterparty, item_name) DO UPDATE SET"
            "  receivable_cents = EXCLUDED.receivable_cents,"
            "  received_cents = EXCLUDED.received_cents,"
            "  confirmed_comp_cents = EXCLUDED.confirmed_comp_cents,"
            "  advanced_cents = EXCLUDED.advanced_cents,"
            "  cost_offset_cents = EXCLUDED.cost_offset_cents,"
            "  due_date = EXCLUDED.due_date, owner_dept = EXCLUDED.owner_dept,"
            "  evidence_status = EXCLUDED.evidence_status,"
            "  voucher_no = EXCLUDED.voucher_no,"
            "  voucher_amount_cents = EXCLUDED.voucher_amount_cents,"
            "  unique_offset_target = EXCLUDED.unique_offset_target,"
            "  lifecycle_state = CASE WHEN :keep THEN fin_fee_ledger.lifecycle_state"
            "    ELSE EXCLUDED.lifecycle_state END,"
            "  campaign_id = CASE WHEN :keep AND EXCLUDED.campaign_id IS NULL"
            "    THEN fin_fee_ledger.campaign_id ELSE EXCLUDED.campaign_id END,"
            "  invoice_discount_type = CASE WHEN :keep THEN fin_fee_ledger.invoice_discount_type"
            "    ELSE EXCLUDED.invoice_discount_type END,"
            "  is_shared_ka_fee = CASE WHEN :keep THEN fin_fee_ledger.is_shared_ka_fee"
            "    ELSE EXCLUDED.is_shared_ka_fee END,"
            "  subsidy_already_in_book_cost = CASE"
            "    WHEN :keep_sibc THEN fin_fee_ledger.subsidy_already_in_book_cost"
            "    ELSE EXCLUDED.subsidy_already_in_book_cost END,"
            "  updated_at = now()"
            " WHERE NOT :create_only"
            " RETURNING entry_id"
        ),
        {
            "t": t_id,
            "p": norm_period,
            "cp": cp,
            "it": item,
            "r": receivable_cents,
            "rc": received_cents,
            "cc": confirmed_comp_cents,
            "ad": advanced_cents,
            "co": cost_offset_cents,
            "dd": due_clean,
            "od": odept,
            "es": ev_st,
            "vn": vno,
            "va": voucher_amount_cents,
            "uot": target,
            "ls": lc_st,
            "cid": cid,
            "idt": idt,
            "ikf": is_shared_ka_fee,
            "sibc": sibc_val,
            "keep": preserve_extensions,
            "keep_sibc": keep_sibc,
            "create_only": create_only,
        },
    ).scalar()
    if row_id is None and create_only:
        raise ValueError("本月同一往来方已登记此费用项目，未覆盖原台账。")
    if row_id is None:
        raise RuntimeError("写入 fin_fee_ledger 未返回 entry_id")
    return int(row_id)


# ---------------------------------------------------------------- 2) 凭证守恒（三态防假平）


@dataclass(frozen=True)
class VoucherRowAllocation:
    """凭证组内单行的入账分摊结果。"""

    entry_id: int
    counterparty: str
    item_name: str
    unique_offset_target: str | None
    confirmed_comp_cents: int
    advanced_cents: int
    cost_offset_cents: int
    allocated_cents: int
    allocation_basis: str
    anomaly_codes: tuple[str, ...]


@dataclass(frozen=True)
class VoucherConservation:
    """一张凭证的守恒校验结果：status 为 balanced / imbalanced / indeterminate 三态。"""

    voucher_no: str
    voucher_amount_cents: int | None
    allocated_total_cents: int
    delta_cents: int | None
    status: str  # "balanced" | "imbalanced" | "indeterminate"
    balanced: bool
    visible_row_count: int
    expected_row_count: int | None
    anomaly_codes: tuple[str, ...]
    rows: tuple[VoucherRowAllocation, ...]


@dataclass(frozen=True)
class VoucherConservationReport:
    session_role: str
    audited_voucher_count: int
    skipped_no_voucher_row_count: int
    balanced_vouchers: tuple[VoucherConservation, ...]
    imbalanced_vouchers: tuple[VoucherConservation, ...]
    indeterminate_vouchers: tuple[VoucherConservation, ...]
    disclosures: tuple[str, ...]


def _voucher_row_allocated_cents(
    target: str | None, comp: int, advanced: int, offset: int
) -> tuple[int, str]:
    if target == "purchase_cost":
        return offset, "cost_offset_cents"
    if target == "platform_or_promo_expense":
        if comp > 0:
            return comp, "confirmed_comp_cents"
        if advanced > 0:
            return advanced, "advanced_cents"
        return 0, "zero"
    if target == "split_by_voucher_evidence":
        return comp + offset, "confirmed_comp_plus_cost_offset"
    return 0, "missing_target"


def audit_voucher_conservation(
    session: Session,
    tenant_id: str,
    *,
    voucher_no: str | None = None,
    period: str | None = None,
    expected_row_counts: Mapping[str, int] | None = None,
    max_rows: int = 5000,
) -> VoucherConservationReport:
    """按 voucher_no 分组校验凭证守恒；非全量账务角色或行数不符时降级 indeterminate 绝不假平。"""
    t_id, s_role, _user = _require_rls_context(session, tenant_id)
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
        raise ValueError("max_rows 必须是正整数")
    where = "tenant_id = :t AND voucher_no IS NOT NULL"
    params: dict[str, Any] = {"t": t_id, "lim": max_rows + 1}
    norm_p: str | None = None
    if period is not None:
        norm_p = _normalize_month_period(period)
        where += (
            " AND voucher_no IN ("
            "SELECT DISTINCT f2.voucher_no FROM fin_fee_ledger f2"
            " WHERE f2.tenant_id = :t AND f2.period = :p AND f2.voucher_no IS NOT NULL)"
        )
        params["p"] = norm_p
    if voucher_no is not None:
        v_clean = _require_text(voucher_no, "voucher_no")
        where += " AND voucher_no = :v"
        params["v"] = v_clean

    rows = session.execute(
        text(
            "SELECT entry_id, counterparty, item_name, voucher_no, voucher_amount_cents,"
            " unique_offset_target, confirmed_comp_cents, advanced_cents, cost_offset_cents"
            f" FROM fin_fee_ledger WHERE {where} ORDER BY voucher_no, entry_id LIMIT :lim"
        ),
        params,
    ).all()
    truncated = len(rows) > max_rows
    if truncated:
        rows = rows[:max_rows]

    skip_sql = "SELECT count(*) FROM fin_fee_ledger WHERE tenant_id = :t AND voucher_no IS NULL"
    skip_params: dict[str, Any] = {"t": t_id}
    if norm_p is not None:
        skip_sql += " AND period = :p"
        skip_params["p"] = norm_p
    skipped = int(session.execute(text(skip_sql), skip_params).scalar() or 0)

    groups: dict[str, list[Any]] = {}
    for r in rows:
        groups.setdefault(str(r.voucher_no), []).append(r)

    full_visibility_role = s_role in _FULL_LEDGER_ROLES
    balanced: list[VoucherConservation] = []
    imbalanced: list[VoucherConservation] = []
    indeterminate: list[VoucherConservation] = []
    disclosures: list[str] = [
        f"审计会话角色={s_role}（全量台账角色={full_visibility_role}）；"
        f"无凭证号记录 {skipped} 行不参与守恒校验"
    ]
    if truncated:
        disclosures.append(f"带凭证记录超过单次上限 {max_rows} 行已截断，末张凭证不可判平")

    for vno, group_rows in groups.items():
        codes: list[str] = []
        row_allocs: list[VoucherRowAllocation] = []
        declared_amounts: set[int] = set()
        amount_missing = False
        allocated_total = 0
        for r in group_rows:
            comp = int(r.confirmed_comp_cents or 0)
            advanced = int(r.advanced_cents or 0)
            offset = int(r.cost_offset_cents or 0)
            target = None if r.unique_offset_target is None else str(r.unique_offset_target)
            row_codes: list[str] = []
            if comp < 0 or advanced < 0 or offset < 0:
                row_codes.append("negative_row_amount")
            if r.voucher_amount_cents is None:
                amount_missing = True
                row_codes.append("missing_voucher_amount")
            else:
                v_amt_i = int(r.voucher_amount_cents)
                if v_amt_i <= 0:
                    row_codes.append("zero_amount_voucher")
                declared_amounts.add(v_amt_i)
            if target is None:
                row_codes.append("missing_unique_offset_target")
            if target == "platform_or_promo_expense" and comp > 0 and advanced > 0:
                disclosures.append(
                    f"凭证 {vno} 行 #{r.entry_id} 同时含确认补偿 {comp} 与垫付 {advanced}，"
                    "分摊口径优先取确认补偿"
                )
            allocated, basis = _voucher_row_allocated_cents(target, comp, advanced, offset)
            allocated_total += allocated
            codes.extend(row_codes)
            row_allocs.append(
                VoucherRowAllocation(
                    entry_id=int(r.entry_id),
                    counterparty=str(r.counterparty),
                    item_name=str(r.item_name),
                    unique_offset_target=target,
                    confirmed_comp_cents=comp,
                    advanced_cents=advanced,
                    cost_offset_cents=offset,
                    allocated_cents=allocated,
                    allocation_basis=basis,
                    anomaly_codes=tuple(row_codes),
                )
            )

        if amount_missing:
            codes.append("missing_voucher_amount")
        if len(declared_amounts) > 1:
            codes.append("header_conflict")
        voucher_amount = next(iter(declared_amounts)) if len(declared_amounts) == 1 else None
        delta: int | None = None
        if voucher_amount is not None:
            delta = allocated_total - voucher_amount
            if delta > 0:
                codes.append("over_allocation")
            elif delta < 0:
                codes.append("under_allocation")

        vis_cnt = len(group_rows)
        exp_cnt = expected_row_counts.get(vno) if expected_row_counts is not None else None
        visibility_suspect = False
        if not full_visibility_role or truncated:
            visibility_suspect = True
            codes.append("partial_visibility_suspected")
        if exp_cnt is not None and vis_cnt != exp_cnt:
            visibility_suspect = True
            codes.append("partial_visibility_suspected")

        ordered_codes = tuple(dict.fromkeys(codes))
        hard_errors = [c for c in ordered_codes if c != "partial_visibility_suspected"]
        if hard_errors or voucher_amount is None:
            status = "imbalanced"
        elif visibility_suspect:
            status = "indeterminate"
        else:
            status = "balanced"

        conservation = VoucherConservation(
            voucher_no=vno,
            voucher_amount_cents=voucher_amount,
            allocated_total_cents=allocated_total,
            delta_cents=delta,
            status=status,
            balanced=(status == "balanced"),
            visible_row_count=vis_cnt,
            expected_row_count=exp_cnt,
            anomaly_codes=ordered_codes,
            rows=tuple(row_allocs),
        )
        if status == "balanced":
            balanced.append(conservation)
        elif status == "indeterminate":
            indeterminate.append(conservation)
            disclosures.append(
                f"凭证 {vno} 可见性无法自证（角色 {s_role}，可见 {vis_cnt} 行/期望 {exp_cnt}），"
                "降级为 indeterminate，绝不假平"
            )
        else:
            imbalanced.append(conservation)
            detail = ", ".join(ordered_codes)
            disclosures.append(
                f"凭证 {vno} 守恒异常 [{detail}]：票面 {voucher_amount} 分，"
                f"分摊合计 {allocated_total} 分，delta {delta} 分"
            )

    if period is not None:
        disclosures.append(
            f"已按期间 {period} 涉及凭证编号汇总跨期全部分录校验凭证守恒（共 {len(groups)} 张）"
        )
    disclosures.append(
        f"共审计 {len(groups)} 张凭证：平衡 {len(balanced)} 张，"
        f"异常 {len(imbalanced)} 张，待核可见性 {len(indeterminate)} 张"
    )
    return VoucherConservationReport(
        session_role=s_role,
        audited_voucher_count=len(groups),
        skipped_no_voucher_row_count=skipped,
        balanced_vouchers=tuple(balanced),
        imbalanced_vouchers=tuple(imbalanced),
        indeterminate_vouchers=tuple(indeterminate),
        disclosures=tuple(disclosures),
    )


# ---------------------------------------------------------------- 3) 单品净毛利（95-100-10+10=-5）


@dataclass(frozen=True)
class PromoProfitBreakdown:
    """单品促销净毛利二拆解（95 − 100 − 10 + 10 = −5 元口径的确定性实现）。"""

    sale_price_cents: int
    book_cost_cents: int
    promo_advance_cents: int
    vendor_subsidy_cents: int
    unique_offset_target: str | None
    subsidy_already_in_book_cost: bool
    effective_cost_cents: int
    gross_profit_one_cents: int
    confirmed_comp_cents: int
    cost_offset_cents: int
    pre_deducted_subsidy_disclosure_cents: int
    net_promo_profit_cents: int
    subsidy_counted_via: str
    disclosures: tuple[str, ...]


def compute_net_promo_profit_cents(
    *,
    sale_price_cents: int,
    book_cost_cents: int,
    promo_advance_cents: int,
    vendor_subsidy_cents: int,
    unique_offset_target: str | None,
    subsidy_already_in_book_cost: bool = False,
    book_cost_is_net: bool = False,
    cost_part_cents: int | None = None,
    expense_part_cents: int | None = None,
) -> PromoProfitBreakdown:
    """纯确定性计算单品净毛利二，严格保证 effective_cost == book_cost - cost_offset 且无负成本。

    95 − 100 − 10 + 10 = −500 分：
    - platform_or_promo_expense：book=10000 -> gp1=-500, comp=+1000, adv=-1000 -> net=-500；
    - purchase_cost：book=10000 -> offset=1000(<=book), eff_cost=9000 -> gp1=+500, comp=0,
      adv=-1000 -> net=-500；
    - subsidy_already_in_book_cost=True（须同时声明 book_cost_is_net=True，且不可与 split 并用）：
      book_cost_cents 传已冲减后的净成本 9000 -> offset=0（本步不再扣）, comp=0,
      pre_deducted_subsidy_disclosure_cents=1000 -> gp1=+500, net=-500；
    - split_by_voucher_evidence：cost_part + expense_part == vendor_subsidy 且 cost_part <= book。
    """
    _require_money(sale_price_cents, "sale_price_cents")
    _require_money(book_cost_cents, "book_cost_cents")
    _require_money(promo_advance_cents, "promo_advance_cents")
    _require_money(vendor_subsidy_cents, "vendor_subsidy_cents")
    target: str | None = None
    if unique_offset_target is not None:
        target = _require_choice(
            unique_offset_target, _UNIQUE_OFFSET_TARGETS, "unique_offset_target"
        )
    if not isinstance(subsidy_already_in_book_cost, bool):
        raise ValueError("subsidy_already_in_book_cost 必须是 bool")
    if not isinstance(book_cost_is_net, bool):
        raise ValueError("book_cost_is_net 必须是 bool")

    if subsidy_already_in_book_cost:
        if not book_cost_is_net:
            raise ValueError(
                "subsidy_already_in_book_cost=True 时必须显式传入 book_cost_is_net=True"
                " 以确认 book_cost_cents 已为扣减补贴后的净成本（防传入未扣账面成本造成虚减）"
            )
        if target == "split_by_voucher_evidence":
            raise ValueError(
                "subsidy_already_in_book_cost=True 与 split_by_voucher_evidence 互斥"
            )

    if target == "split_by_voucher_evidence":
        if cost_part_cents is None or expense_part_cents is None:
            raise ValueError(
                "split_by_voucher_evidence 必须显式传入 cost_part_cents 与 expense_part_cents"
            )
        _require_money(cost_part_cents, "cost_part_cents")
        _require_money(expense_part_cents, "expense_part_cents")
        if cost_part_cents + expense_part_cents != vendor_subsidy_cents:
            raise ValueError(
                f"split_by_voucher_evidence 拆分 {cost_part_cents} + {expense_part_cents}"
                f" 必须等于 vendor_subsidy_cents {vendor_subsidy_cents}"
            )
        if cost_part_cents > book_cost_cents:
            raise ValueError(
                f"cost_part_cents {cost_part_cents} 不能超过账面成本 {book_cost_cents}"
                "（禁止负成本）"
            )
    elif cost_part_cents is not None or expense_part_cents is not None:
        raise ValueError(
            "cost_part_cents / expense_part_cents 仅允许在 split_by_voucher_evidence 传入"
        )

    disclosures: list[str] = []
    offset = 0
    comp = 0
    pre_deducted = 0
    effective_cost = book_cost_cents

    if subsidy_already_in_book_cost:
        # book_cost_cents 已是净成本，本步 cost_offset_cents=0（保证 effective==book-offset）
        offset = 0
        comp = 0
        pre_deducted = vendor_subsidy_cents
        effective_cost = book_cost_cents
        counted_via = "already_in_book_cost"
        disclosures.append(
            f"账面净成本已含前期补贴冲减 {vendor_subsidy_cents} 分：确认补偿强制为 0，防重复抵扣"
        )
    elif target == "purchase_cost":
        if vendor_subsidy_cents > book_cost_cents:
            raise ValueError(
                f"vendor_subsidy_cents {vendor_subsidy_cents} 超过账面成本 {book_cost_cents}"
                "（成本冲减不允许产出负成本）"
            )
        offset = vendor_subsidy_cents
        comp = 0
        effective_cost = book_cost_cents - vendor_subsidy_cents
        counted_via = "purchase_cost_offset"
    elif target == "platform_or_promo_expense":
        offset = 0
        comp = vendor_subsidy_cents
        effective_cost = book_cost_cents
        counted_via = "expense_compensation"
    elif target == "split_by_voucher_evidence":
        if cost_part_cents is None or expense_part_cents is None:
            raise RuntimeError("split 拆分金额缺失")
        offset = cost_part_cents
        comp = expense_part_cents
        effective_cost = book_cost_cents - cost_part_cents
        counted_via = "split_by_voucher_evidence"
    else:
        offset = 0
        comp = 0
        effective_cost = book_cost_cents
        counted_via = "not_attributed"
        if vendor_subsidy_cents > 0:
            disclosures.append("厂家补贴未归属唯一口径：保守起见既不冲减成本也不计补偿")

    gross_profit_one = sale_price_cents - effective_cost
    net = gross_profit_one + comp - promo_advance_cents
    disclosures.append(
        f"净毛利二 = 毛利一 {gross_profit_one} + 确认补偿 {comp} − 垫付 {promo_advance_cents}"
        f" = {net} 分；本步冲减成本 {offset} 分、前置已含补贴 {pre_deducted} 分仅披露"
    )
    return PromoProfitBreakdown(
        sale_price_cents=sale_price_cents,
        book_cost_cents=book_cost_cents,
        promo_advance_cents=promo_advance_cents,
        vendor_subsidy_cents=vendor_subsidy_cents,
        unique_offset_target=target,
        subsidy_already_in_book_cost=subsidy_already_in_book_cost,
        effective_cost_cents=effective_cost,
        gross_profit_one_cents=gross_profit_one,
        confirmed_comp_cents=comp,
        cost_offset_cents=offset,
        pre_deducted_subsidy_disclosure_cents=pre_deducted,
        net_promo_profit_cents=net,
        subsidy_counted_via=counted_via,
        disclosures=tuple(disclosures),
    )


# ---------------------------------------------------- 4) 重复抵扣审计（联动凭证守恒+跨行）


@dataclass(frozen=True)
class DoubleCountingViolation:
    entry_id: int
    counterparty: str
    item_name: str
    rule_code: str
    confirmed_comp_cents: int
    cost_offset_cents: int
    detail: str


@dataclass(frozen=True)
class DoubleCountingAuditReport:
    period: str
    empty_scope: bool
    raw_gross_profit_two_cents: int
    safe_gross_profit_two_cents: int
    suspected_double_count_cents: int
    total_confirmed_comp_cents: int
    total_advanced_cents: int
    total_cost_offset_cents: int
    violation_count: int
    violations: tuple[DoubleCountingViolation, ...]
    disclosures: tuple[str, ...]


def audit_promo_subsidy_double_counting(
    session: Session, tenant_id: str, period: str, gross_profit_one_cents: int
) -> DoubleCountingAuditReport:
    """识别毛利二单行、净价开票与跨行重复抵扣违规；与凭证守恒联动校验，剔除违规补偿产出安全毛利二。"""
    t_id, _role, _user = _require_rls_context(session, tenant_id)
    norm_period = _normalize_month_period(period)
    _require_signed_int(gross_profit_one_cents, "gross_profit_one_cents")

    rows = session.execute(
        text(
            "SELECT entry_id, counterparty, item_name, unique_offset_target, voucher_no,"
            " voucher_amount_cents, confirmed_comp_cents, advanced_cents, cost_offset_cents,"
            " subsidy_already_in_book_cost, COALESCE(is_shared_ka_fee, FALSE) AS is_shared_ka_fee"
            " FROM fin_fee_ledger WHERE tenant_id = :t AND period = :p ORDER BY entry_id"
        ),
        {"t": t_id, "p": norm_period},
    ).all()

    # Fable P1-1：共同 KA 费用（is_shared_ka_fee=True）单列披露，绝不混入单期毛利二口径
    shared_rows = [r for r in rows if bool(r.is_shared_ka_fee)]
    non_shared_rows = [r for r in rows if not bool(r.is_shared_ka_fee)]
    shared_ka_adv = sum(int(r.advanced_cents or 0) for r in shared_rows)
    shared_ka_comp = sum(int(r.confirmed_comp_cents or 0) for r in shared_rows)
    shared_ka_off = sum(int(r.cost_offset_cents or 0) for r in shared_rows)

    # 预先审计本期涉及的所有凭证（将双计审计与凭证守恒强制联动，彻底堵死 1 分凭证绕过，Opus P0-2）
    voucher_nos = sorted({str(r.voucher_no) for r in non_shared_rows if r.voucher_no is not None})
    voucher_map: dict[str, VoucherConservation] = {}
    for vno in voucher_nos:
        vrep = audit_voucher_conservation(session, t_id, voucher_no=vno)
        for vc in (
            *vrep.balanced_vouchers,
            *vrep.imbalanced_vouchers,
            *vrep.indeterminate_vouchers,
        ):
            voucher_map[vc.voucher_no] = vc

    # 跨行/凭证超额双计检测：任意带凭证号记录若合计超票面或凭证非 balanced 均拦截（Opus P0-2）
    cross_row_exceeded_vouchers: set[str] = set()
    voucher_row_sums: dict[str, tuple[int, int, int | None]] = {}
    for vno, vc in voucher_map.items():
        sum_comp = sum(row.confirmed_comp_cents for row in vc.rows)
        sum_off = sum(row.cost_offset_cents for row in vc.rows)
        voucher_row_sums[vno] = (sum_comp, sum_off, vc.voucher_amount_cents)
        if (
            vc.voucher_amount_cents is None
            or vc.voucher_amount_cents <= 0
            or (sum_comp > 0 and sum_comp + sum_off > vc.voucher_amount_cents)
        ):
            cross_row_exceeded_vouchers.add(vno)

    violations: list[DoubleCountingViolation] = []
    total_comp = total_adv = total_offset = excluded_comp = 0
    for r in non_shared_rows:
        comp = int(r.confirmed_comp_cents or 0)
        adv = int(r.advanced_cents or 0)
        off = int(r.cost_offset_cents or 0)
        target = None if r.unique_offset_target is None else str(r.unique_offset_target)
        row_vno = None if r.voucher_no is None else str(r.voucher_no)
        vamt = None if r.voucher_amount_cents is None else int(r.voucher_amount_cents)
        already_net = bool(r.subsidy_already_in_book_cost)

        total_comp += comp
        total_adv += adv
        total_offset += off

        rule_code = ""
        detail = ""
        if already_net and comp > 0:
            rule_code = "comp_on_already_net_cost"
            detail = "净价开票已冲减账面成本（subsidy_already_in_book_cost=True），禁止再挂确认补偿"
        elif target == "purchase_cost" and comp > 0:
            rule_code = "cost_offset_with_expense_comp"
            detail = "成本冲减归属却同时挂确认补偿，补贴涉嫌重复计入毛利二"
        elif target == "platform_or_promo_expense" and off > 0:
            rule_code = "expense_comp_with_cost_offset"
            detail = "费用补偿归属却同时挂已冲减成本，补贴涉嫌重复计入毛利二"
        elif comp > 0 and off > 0:
            if (
                target != "split_by_voucher_evidence"
                or row_vno is None
                or vamt is None
                or vamt <= 0
            ):
                rule_code = "ambiguous_double_count_without_voucher_evidence"
                detail = "确认补偿与已冲减成本并存，且无合法 split_by_voucher_evidence 凭证证据"
            elif comp + off > vamt:
                rule_code = "split_exceeds_voucher_amount"
                detail = f"单行拆分合计 {comp + off} 分超过票面金额 {vamt} 分"
            else:
                vc_opt = voucher_map.get(row_vno)
                if vc_opt is None or vc_opt.status != "balanced":
                    rule_code = "split_voucher_not_balanced"
                    st = vc_opt.status if vc_opt is not None else "missing"
                    detail = f"拆分凭证 {row_vno} 守恒状态为 {st}，未通过全量凭证守恒校验"
        elif row_vno is not None and comp > 0 and row_vno in cross_row_exceeded_vouchers:
            sc, so, va = voucher_row_sums[row_vno]
            rule_code = "cross_row_voucher_double_count"
            detail = (
                f"同凭证 {row_vno} 跨行确认补偿 {sc} + 成本冲减 {so} 超过票面 {va} 分，"
                "涉嫌双计/超配"
            )
        elif row_vno is not None and comp > 0:
            vc_any = voucher_map.get(row_vno)
            if vc_any is None or vc_any.status != "balanced":
                rule_code = "voucher_not_balanced_for_comp"
                st_any = vc_any.status if vc_any is not None else "missing"
                detail = (
                    f"确认补偿行关联凭证 {row_vno} 守恒状态为 {st_any}，"
                    "未通过全量守恒校验，补偿从安全毛利二中剔除"
                )

        if rule_code:
            violations.append(
                DoubleCountingViolation(
                    entry_id=int(r.entry_id),
                    counterparty=str(r.counterparty),
                    item_name=str(r.item_name),
                    rule_code=rule_code,
                    confirmed_comp_cents=comp,
                    cost_offset_cents=off,
                    detail=detail,
                )
            )
            excluded_comp += comp

    raw_gp2 = gross_profit_one_cents + total_comp - total_adv
    safe_gp2 = gross_profit_one_cents + (total_comp - excluded_comp) - total_adv
    empty_scope = len(rows) == 0
    disclosures = [
        f"期间 {norm_period} 审计非共享台账 {len(non_shared_rows)} 行"
        f"（毛利一 {gross_profit_one_cents} 分）",
        f"raw 毛利二 = 毛利一 + 确认补偿 {total_comp} − 垫付 {total_adv} = {raw_gp2} 分",
        f"safe 毛利二剔除 {len(violations)} 行违规补偿合计 {excluded_comp} 分后为 {safe_gp2} 分",
        f"已冲减成本合计 {total_offset} 分仅披露，绝不计入毛利二",
    ]
    if shared_rows:
        disclosures.append(
            f"共同 KA 费用 {len(shared_rows)} 行（垫付 {shared_ka_adv} 分、"
            f"确认补偿 {shared_ka_comp} 分、成本冲减 {shared_ka_off} 分）"
            "已隔离单列披露，未并入毛利二"
        )
    if empty_scope:
        disclosures.append(
            f"期间 {norm_period} 在当前权限下无台账记录（empty_scope=True），不视为已核平安"
        )
    return DoubleCountingAuditReport(
        period=norm_period,
        empty_scope=empty_scope,
        raw_gross_profit_two_cents=raw_gp2,
        safe_gross_profit_two_cents=safe_gp2,
        suspected_double_count_cents=excluded_comp,
        total_confirmed_comp_cents=total_comp,
        total_advanced_cents=total_adv,
        total_cost_offset_cents=total_offset,
        violation_count=len(violations),
        violations=tuple(violations),
        disclosures=tuple(disclosures),
    )


# ---------------------------------------------------------------- 5) 票面折让（mixed 强制双部拆分）


@dataclass(frozen=True)
class InvoiceDiscountDecision:
    """票面折让口径裁决。net_inversion_locked=True 时绝不反算净成本、不判定净倒挂。"""

    invoice_discount_type: str
    policy_verified: bool
    policy_discount_cents: int | None
    current_order_part_cents: int | None
    pool_part_cents: int | None
    net_cost_cents: int | None
    net_cost_basis: str
    net_inversion_locked: bool
    net_inversion_cents: int | None
    is_net_inversion: bool | None
    disclosures: tuple[str, ...]


def evaluate_invoice_discount_policy(
    invoice_discount_type: str,
    *,
    sale_price_cents: int,
    book_cost_cents: int,
    policy_discount_cents: int | None = None,
    policy_verified: bool = False,
    current_order_part_cents: int | None = None,
    pool_part_cents: int | None = None,
) -> InvoiceDiscountDecision:
    """严格区分 4 种票面折让口径；mixed_by_policy 强制拆出当单支持与前置池两部分（Opus P1）。"""
    idt = _require_choice(invoice_discount_type, _INVOICE_DISCOUNT_TYPES, "invoice_discount_type")
    _require_money(sale_price_cents, "sale_price_cents")
    _require_money(book_cost_cents, "book_cost_cents")
    _require_optional_money(policy_discount_cents, "policy_discount_cents")
    _require_optional_money(current_order_part_cents, "current_order_part_cents")
    _require_optional_money(pool_part_cents, "pool_part_cents")
    if not isinstance(policy_verified, bool):
        raise ValueError("policy_verified 必须是 bool")

    disclosures: list[str] = []
    net_cost: int | None = None
    basis = "not_computable"
    locked = True
    inversion: int | None = None
    is_inv: bool | None = None

    if idt == "prior_discount_pool_redemption":
        net_cost = book_cost_cents
        basis = "book_cost"
        locked = False
        if policy_discount_cents is not None:
            disclosures.append(
                f"前置折让池兑现 {policy_discount_cents} 分仅披露，绝不冲减当单净成本"
            )
        inversion = sale_price_cents - book_cost_cents
        if policy_verified:
            is_inv = inversion < 0
        else:
            is_inv = None
            disclosures.append("池兑现政策未核验：仅展示账面成本差额，不作最终净倒挂定性")
    elif idt == "current_order_price_support":
        if (
            policy_verified
            and policy_discount_cents is not None
            and policy_discount_cents <= book_cost_cents
        ):
            net_cost = book_cost_cents - policy_discount_cents
            basis = "book_cost_minus_current_order_support"
            locked = False
            inversion = sale_price_cents - net_cost
            is_inv = inversion < 0
        else:
            if not policy_verified:
                disclosures.append("当单价格支持政策未核验：锁定，不反算净成本、不判定净倒挂")
            if policy_discount_cents is None:
                disclosures.append("缺少有效 policy_discount_cents：锁定")
            elif policy_discount_cents > book_cost_cents:
                disclosures.append(
                    f"policy_discount_cents {policy_discount_cents} "
                    f"超过账面成本 {book_cost_cents}：锁定"
                )
    elif idt == "mixed_by_policy":
        sum_ok = (
            current_order_part_cents is not None
            and pool_part_cents is not None
            and (
                policy_discount_cents is None
                or current_order_part_cents + pool_part_cents == policy_discount_cents
            )
        )
        if (
            policy_verified
            and sum_ok
            and current_order_part_cents is not None
            and current_order_part_cents <= book_cost_cents
        ):
            net_cost = book_cost_cents - current_order_part_cents
            basis = "book_cost_minus_mixed_current_order_part"
            locked = False
            inversion = sale_price_cents - net_cost
            is_inv = inversion < 0
            disclosures.append(
                f"mixed 口径已按政策拆解：仅扣减当单支持 {current_order_part_cents} 分，"
                f"前置池兑现 {pool_part_cents} 分单列披露绝不冲减当单成本"
            )
        else:
            if not policy_verified:
                disclosures.append("mixed 折让政策未核验：锁定，不反算净成本")
            if current_order_part_cents is None or pool_part_cents is None:
                disclosures.append(
                    "mixed_by_policy 必须显式拆出 current_order_part_cents 与 pool_part_cents：锁定"
                )
            elif (
                policy_discount_cents is not None
                and current_order_part_cents + pool_part_cents != policy_discount_cents
            ):
                disclosures.append(
                    f"mixed 拆分 {current_order_part_cents} + {pool_part_cents} "
                    f"不等于总额 {policy_discount_cents}：锁定"
                )
            elif current_order_part_cents > book_cost_cents:
                disclosures.append(
                    f"当单支持部分 {current_order_part_cents} 超过账面成本 {book_cost_cents}：锁定"
                )
    else:
        disclosures.append(
            "票面折让来源未核验（source_unverified）：绝不反算净成本，绝不判定净倒挂"
        )

    return InvoiceDiscountDecision(
        invoice_discount_type=idt,
        policy_verified=policy_verified,
        policy_discount_cents=policy_discount_cents,
        current_order_part_cents=current_order_part_cents,
        pool_part_cents=pool_part_cents,
        net_cost_cents=net_cost,
        net_cost_basis=basis,
        net_inversion_locked=locked,
        net_inversion_cents=inversion,
        is_net_inversion=is_inv,
        disclosures=tuple(disclosures),
    )


# ---------------------------------------------------------------- 6) 自费活动 ROI（全守卫加固）


@dataclass(frozen=True)
class WindowStats:
    """一个统计窗口（活动期/基期/复盘期）的净额、毛利与数据缺口统计。"""

    label: str
    start_date: date
    end_date: date
    days: int
    order_count: int
    line_count: int
    missing_cost_line_count: int
    zero_cost_line_count: int
    affected_net_sales_cents: int
    net_sales_cents: int
    gross_profit_cents: int
    daily_avg_net_sales_cents: Decimal
    daily_avg_gross_profit_cents: Decimal


_ROI_MISSING_EVIDENCE: dict[str, tuple[str, str]] = {
    "not_computable_incomplete_coverage": (
        "insufficient_benefit_evidence",
        "销售或售后逐日覆盖未完整核实，增量收益待核。",
    ),
    "not_computable_review_not_due": (
        "insufficient_benefit_evidence",
        "复盘截止日未到，增量收益待核。",
    ),
    "not_computable_missing_baseline": (
        "insufficient_benefit_evidence",
        "基期无有效订单明细，活动增量收益待核。",
    ),
    "not_computable_empty_window": (
        "insufficient_benefit_evidence",
        "活动期、基期或 T+N 复盘期无有效订单明细，活动增量收益待核。",
    ),
    "not_computable_missing_cost": (
        "insufficient_benefit_evidence",
        "缺有效成本或存在 0 成本占位，活动增量收益待核，绝不按 0 补齐。",
    ),
    "not_computable_post_review_reversal": (
        "insufficient_benefit_evidence",
        "发现跨期或跨窗口红冲，活动增量收益待核。",
    ),
    "not_computable_missing_campaign_fees": (
        "insufficient_cost_evidence",
        "缺少活动 ID 绑定的自担费用，自费净投入待核。",
    ),
    "not_computable_nonpositive_net_investment": (
        "insufficient_cost_evidence",
        "自费净投入不大于 0，活动投入与确认补偿待核。",
    ),
    "not_computable_unverified_fees": (
        "insufficient_cost_evidence",
        "费用凭证缺失、未核、过期、失衡或补偿冲突，自费净投入待核。",
    ),
    "not_computable_missing_scope": (
        "scope_mismatch",
        "活动商品与客户范围均缺失，不能用全公司同期变化评价活动投产。",
    ),
    "not_computable_overlapping_baseline": (
        "scope_mismatch",
        "活动期或复盘期与基期时间重叠，前后范围不一致。",
    ),
}


@dataclass(frozen=True)
class CampaignROIReport:
    """自费活动 ROI 报告：严禁季节系数，共同 KA 全口径隔离，缺成本/0 成本/空基期/跨期红冲必锁定。"""

    tenant_id: str
    campaign_id: str
    campaign_period: str
    baseline_period: str
    t_plus_days: int
    seasonal_factor_applied: bool
    campaign: WindowStats
    baseline: WindowStats
    review: WindowStats
    missing_cost_line_count: int
    zero_cost_line_count: int
    cross_period_reversal_count: int
    cross_period_reversal_cents: int
    self_funded_advanced_cents: int
    self_funded_confirmed_comp_cents: int
    self_funded_net_investment_cents: int
    unallocated_shared_ka_fee_cents: int
    unallocated_shared_ka_comp_cents: int
    unallocated_shared_ka_offset_cents: int
    shared_ka_fee_line_count: int
    null_shared_flag_line_count: int
    review_uplift_net_sales_cents: int
    review_uplift_gross_profit_cents: int
    roi: Decimal | None
    roi_health_line: Decimal | None
    health_status: str
    disclosures: tuple[str, ...]
    coverage_gaps: tuple[str, ...] = ()
    as_of_date: date | None = None
    investment_verified: bool = True

    @property
    def roi_status(self) -> str:
        if self.roi is not None:
            return "ok"
        return _ROI_MISSING_EVIDENCE.get(
            self.health_status, ("insufficient_benefit_evidence", "")
        )[0]

    @property
    def missing_evidence(self) -> list[str]:
        if self.roi is not None:
            return []
        reason = _ROI_MISSING_EVIDENCE.get(
            self.health_status, ("", "活动增量收益或投入证据不足，ROI 待核。")
        )[1]
        reasons = [reason, *self.coverage_gaps]
        if not self.investment_verified and self.roi_status != "insufficient_cost_evidence":
            reasons.append("活动自费投入凭证待核。")
        return reasons

    @property
    def benefit_cents(self) -> int | None:
        if self.coverage_gaps or self.roi_status in {
            "insufficient_benefit_evidence", "scope_mismatch"
        }:
            return None
        return self.review_uplift_gross_profit_cents

    @property
    def investment_cents(self) -> int | None:
        if not self.investment_verified or self.roi_status == "scope_mismatch":
            return None
        if self.health_status in {
            "not_computable_missing_campaign_fees", "not_computable_unverified_fees"
        }:
            return None
        return self.self_funded_net_investment_cents

    @property
    def roi_pct(self) -> Decimal | None:
        if self.roi is None:
            return None
        with localcontext() as ctx:
            ctx.prec = 34
            return self.roi * Decimal(100)


def _validate_optional_int_ids(ids: Sequence[int] | None, name: str) -> tuple[int, ...] | None:
    if ids is None:
        return None
    out: list[int] = []
    for item in ids:
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            raise ValueError(f"{name} 元素必须为正整数，收到 {item!r}")
        out.append(item)
    if not out:
        raise ValueError(f"{name} 传入时不能为空序列")
    return tuple(dict.fromkeys(out))


def _window_stats(
    session: Session,
    tenant_id: str,
    label: str,
    start: date,
    end: date,
    *,
    product_ids: tuple[int, ...] | None = None,
    customer_ids: tuple[int, ...] | None = None,
) -> WindowStats:
    """窗口净额与毛利统计：强制 confirmed、对称扣同窗红冲与同窗退货，支持商品/客户范围限定。"""
    params: dict[str, Any] = {"t": tenant_id, "d1": start, "d2": end}
    prod_clause = ""
    ret_prod_clause = ""
    cust_clause = ""
    ret_cust_clause = ""
    if product_ids is not None:
        params["pids"] = list(product_ids)
        prod_clause = " AND l.product_id = ANY(:pids)"
        ret_prod_clause = " AND rl.product_id = ANY(:pids)"
    if customer_ids is not None:
        params["cids"] = list(customer_ids)
        cust_clause = (
            " AND (o.billing_customer_id = ANY(:cids) OR o.delivery_store_id = ANY(:cids))"
        )
        ret_cust_clause = (
            " AND (r.customer_id = ANY(:cids)"
            "      OR EXISTS (SELECT 1 FROM std_customers c"
            "                 WHERE c.tenant_id = :t AND c.customer_id = r.customer_id"
            "                   AND COALESCE(c.billing_customer_id, c.customer_id) = ANY(:cids)))"
        )

    over_ret_cte = over_returned_source_lines_sql(pe_param=":d2", inclusive_end=True)
    sales_eff_cost = (
        "(CASE WHEN l.line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL"
        " ELSE COALESCE(NULLIF(l.cost_amount_cents, 0),"
        "               l.base_qty * NULLIF(l.unit_cost_cents, 0)) END)"
    )
    sales_missing = (
        "(l.line_id IN (SELECT source_line_id FROM over_ret_lines)"
        " OR (NULLIF(l.unit_cost_cents, 0) IS NULL"
        "     AND NULLIF(l.cost_amount_cents, 0) IS NULL))"
    )
    ret_sign = "CASE WHEN COALESCE(r.is_reversal, FALSE) THEN -1 ELSE 1 END"
    sales_sql = text(
        f"WITH over_ret_lines AS MATERIALIZED {over_ret_cte}, "
        "scoped_sales AS ("
        " SELECT o.order_id, o.is_reversal, o.original_doc_id, l.line_id, l.product_id,"
        "        l.base_qty, l.trade_qty, l.trade_unit_price_cents, l.is_free_gift,"
        "        l.unit_cost_cents, l.cost_amount_cents,"
        f"       {sales_missing} AS is_missing_cost,"
        f"       {sales_eff_cost} AS eff_cost"
        " FROM std_sales_orders o"
        f" JOIN {COSTED_SALES_LINES_SQL} l ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id"
        " WHERE o.tenant_id = :t"
        "   AND o.order_status = 'confirmed'"
        "   AND o.business_date BETWEEN :d1 AND :d2"
        "   AND NOT (COALESCE(o.is_reversal, FALSE) = FALSE AND EXISTS ("
        "     SELECT 1 FROM std_sales_orders rev0"
        "     WHERE rev0.tenant_id = o.tenant_id AND rev0.is_reversal = TRUE"
        "       AND rev0.order_status = 'confirmed'"
        "       AND rev0.original_doc_id = o.order_id"
        "       AND rev0.business_date BETWEEN :d1 AND :d2"
        "       AND NOT EXISTS ("
        "         SELECT 1 FROM std_sales_order_lines x"
        "         WHERE x.order_id = rev0.order_id AND x.tenant_id = o.tenant_id"
        "       )"
        "   ))"
        f"{prod_clause}{cust_clause}"
        "), rev_by_orig_sku AS ("
        " SELECT original_doc_id AS order_id, product_id, SUM(base_qty) AS rev_qty"
        " FROM scoped_sales"
        " WHERE COALESCE(is_reversal, FALSE) = TRUE AND original_doc_id IS NOT NULL"
        " GROUP BY original_doc_id, product_id"
        "), active_orig_skus AS ("
        " SELECT s.order_id, s.product_id"
        " FROM scoped_sales s"
        " WHERE COALESCE(s.is_reversal, FALSE) = FALSE"
        " GROUP BY s.order_id, s.product_id"
        " HAVING SUM(s.base_qty) > COALESCE(("
        "   SELECT r.rev_qty FROM rev_by_orig_sku r"
        "   WHERE r.order_id = s.order_id AND r.product_id = s.product_id"
        " ), 0)"
        ") "
        "SELECT "
        " (SELECT COUNT(DISTINCT order_id) FROM active_orig_skus) AS order_count,"
        " COUNT(s.line_id) FILTER ("
        "   WHERE COALESCE(s.is_reversal, FALSE) = FALSE"
        "     AND EXISTS (SELECT 1 FROM active_orig_skus a"
        "                 WHERE a.order_id = s.order_id AND a.product_id = s.product_id)"
        " ) AS line_count,"
        " COALESCE(SUM(CASE WHEN s.is_missing_cost THEN 1 ELSE 0 END), 0)"
        "   AS missing_cost_lines,"
        " COALESCE(SUM(CASE WHEN s.unit_cost_cents = 0"
        "   AND NULLIF(s.cost_amount_cents, 0) IS NULL"
        "   THEN 1 ELSE 0 END), 0) AS zero_cost_lines,"
        " COALESCE(ROUND(SUM(CASE WHEN s.is_missing_cost"
        "   AND COALESCE(s.is_free_gift, FALSE) = FALSE"
        "   THEN ABS(s.trade_qty * s.trade_unit_price_cents)"
        "   ELSE 0 END)), 0)::BIGINT AS affected_net_sales_cents,"
        " COALESCE(ROUND(SUM(CASE WHEN COALESCE(s.is_free_gift, FALSE) = FALSE"
        "   THEN (CASE WHEN COALESCE(s.is_reversal, FALSE) THEN -1 ELSE 1 END)"
        "        * s.trade_qty * s.trade_unit_price_cents"
        "   ELSE 0 END)), 0)::BIGINT AS net_sales_cents,"
        " COALESCE(ROUND(SUM(CASE WHEN s.eff_cost > 0"
        "   THEN (CASE WHEN COALESCE(s.is_reversal, FALSE) THEN -1 ELSE 1 END)"
        "        * ((CASE WHEN COALESCE(s.is_free_gift, FALSE) THEN 0"
        "                 ELSE s.trade_qty * s.trade_unit_price_cents END)"
        "           - s.eff_cost)"
        "   ELSE 0 END)), 0)::BIGINT AS gross_profit_cents"
        " FROM scoped_sales s"
    )
    row = session.execute(sales_sql, params).one()

    # 同窗退货扣减（带符号逐行净额：退货红冲按负号回补净销与毛利一）
    ret_eff_cost = (
        "(CASE WHEN rl.source_line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL"
        " WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0"
        " THEN sol.cost_amount_cents::numeric / sol.base_qty"
        " ELSE NULLIF(sol.unit_cost_cents, 0) END)"
    )
    ret_missing = f"{ret_eff_cost} IS NULL"
    ret_sql = text(
        f"WITH over_ret_lines AS MATERIALIZED {over_ret_cte} "
        "SELECT COUNT(rl.line_id) AS ret_line_count,"
        f" COALESCE(SUM(CASE WHEN {ret_missing} THEN 1 ELSE 0 END), 0)"
        "   AS ret_missing_cost,"
        " COALESCE(SUM(CASE WHEN sol.unit_cost_cents = 0"
        "   AND NULLIF(sol.cost_amount_cents, 0) IS NULL"
        "   THEN 1 ELSE 0 END), 0) AS ret_zero_cost,"
        f" COALESCE(ROUND(SUM(CASE WHEN {ret_missing}"
        "   AND NOT (COALESCE(rl.is_free_gift, FALSE) OR COALESCE(sol.is_free_gift, FALSE))"
        "   THEN ABS(rl.trade_qty * rl.trade_unit_price_cents)"
        "   ELSE 0 END)), 0)::BIGINT AS ret_affected_sales,"
        " COALESCE(ROUND(SUM(CASE WHEN NOT (COALESCE(rl.is_free_gift, FALSE)"
        " OR COALESCE(sol.is_free_gift, FALSE))"
        f"   THEN {ret_sign} * rl.trade_qty * rl.trade_unit_price_cents"
        "   ELSE 0 END)), 0)::BIGINT AS ret_sales_cents,"
        f" COALESCE(ROUND(SUM(CASE WHEN {ret_eff_cost} IS NOT NULL"
        f"   THEN ((CASE WHEN rl.is_free_gift OR sol.is_free_gift THEN 0"
        "              ELSE rl.trade_qty * rl.trade_unit_price_cents END)"
        f"        - (rl.base_qty * {ret_eff_cost})) * {ret_sign}"
        "   ELSE 0 END)), 0)::BIGINT AS ret_gp_cents"
        " FROM std_returns r"
        " JOIN std_return_lines rl ON rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id"
        f" LEFT JOIN {COSTED_SALES_LINES_SQL} sol"
        "   ON sol.line_id = rl.source_line_id AND sol.tenant_id = r.tenant_id"
        " WHERE r.tenant_id = :t"
        "   AND r.return_status = 'confirmed'"
        "   AND r.business_date BETWEEN :d1 AND :d2"
        "   AND NOT (COALESCE(r.is_reversal, FALSE) = FALSE AND EXISTS ("
        "     SELECT 1 FROM std_returns rev0"
        "     WHERE rev0.tenant_id = r.tenant_id AND rev0.is_reversal = TRUE"
        "       AND rev0.return_status = 'confirmed'"
        "       AND rev0.original_doc_id = r.return_id"
        "       AND rev0.business_date BETWEEN :d1 AND :d2"
        "       AND NOT EXISTS ("
        "         SELECT 1 FROM std_return_lines x"
        "         WHERE x.return_id = rev0.return_id AND x.tenant_id = r.tenant_id"
        "       )"
        "   ))"
        f"{ret_prod_clause}{ret_cust_clause}"
    )
    rrow = session.execute(ret_sql, params).one()

    # 无明细单头退货：仅统计未被已确认红冲抵消的非红冲无明细退货
    # （防止有明细退货的单头红冲跨单抵消未拆退货）
    hrow = session.execute(
        text(
            "SELECT COUNT(*) AS cnt,"
            " COALESCE(SUM(GREATEST(COALESCE(r.header_return_amount_cents, 0), 0)), 0)::BIGINT"
            "   AS amt"
            " FROM std_returns r"
            " WHERE r.tenant_id = :t AND COALESCE(r.is_reversal, FALSE) = FALSE"
            "   AND r.return_status = 'confirmed'"
            "   AND r.business_date BETWEEN :d1 AND :d2"
            "   AND NOT EXISTS (SELECT 1 FROM std_return_lines rl"
            "                    WHERE rl.return_id = r.return_id"
            "                      AND rl.tenant_id = r.tenant_id)"
            "   AND NOT EXISTS (SELECT 1 FROM std_returns rv"
            "                    WHERE rv.tenant_id = r.tenant_id AND rv.is_reversal = TRUE"
            "                      AND rv.return_status = 'confirmed'"
            "                      AND rv.original_doc_id = r.return_id"
            "                      AND rv.business_date BETWEEN :d1 AND :d2)"
            f"{ret_cust_clause}"
        ),
        params,
    ).one()
    hdr_ret_missing = int(hrow.cnt or 0)
    hdr_ret_sales = int(hrow.amt or 0) if product_ids is None else 0

    days = (end - start).days + 1
    net = int(row.net_sales_cents or 0) - int(rrow.ret_sales_cents or 0) - hdr_ret_sales
    gp = int(row.gross_profit_cents or 0) - int(rrow.ret_gp_cents or 0)
    with localcontext() as ctx:
        ctx.prec = 34
        daily_net = Decimal(net) / Decimal(days)
        daily_gp = Decimal(gp) / Decimal(days)
    return WindowStats(
        label=label,
        start_date=start,
        end_date=end,
        days=days,
        order_count=int(row.order_count or 0),
        line_count=int(row.line_count or 0),
        missing_cost_line_count=max(
            0,
            int(row.missing_cost_lines or 0)
            + int(rrow.ret_missing_cost or 0)
            + hdr_ret_missing,
        ),
        zero_cost_line_count=max(
            0, int(row.zero_cost_lines or 0) + int(rrow.ret_zero_cost or 0)
        ),
        affected_net_sales_cents=(
            int(row.affected_net_sales_cents or 0)
            + int(rrow.ret_affected_sales or 0)
            + hdr_ret_sales
        ),
        net_sales_cents=net,
        gross_profit_cents=gp,
        daily_avg_net_sales_cents=daily_net,
        daily_avg_gross_profit_cents=daily_gp,
    )


def _roi_coverage_gaps(
    session: Session, tenant: str, window: WindowStats, label: str,
) -> list[str]:
    """三窗为闭区间。没有订单的日期也要有两个域的逐日同步证明。"""
    first, last = window.start_date, window.end_date
    coverage = return_coverage_for_period(
        session, tenant, first.isoformat(), (last + timedelta(days=1)).isoformat()
    )
    rows = session.execute(
        text("""
            SELECT DISTINCT ON (domain, business_date) domain, business_date, status
            FROM sync_batch_coverage
            WHERE tenant_id=:t AND domain IN ('sales_lines','returns')
              AND business_date BETWEEN :first AND :last
            ORDER BY domain, business_date, coverage_id DESC
        """),
        {"t": tenant, "first": first, "last": last},
    )
    complete = {(domain, day) for domain, day, status in rows if status == "complete"}
    gaps = []
    for key, name in (("sales_lines", "销售"), ("returns", "售后")):
        missing = [
            str(day)
            for day in (first + timedelta(days=n) for n in range(window.days))
            if (key, day) not in complete
        ]
        if missing:
            gaps.append(f"{label}{name}覆盖待核（{key}）{'、'.join(missing)}")
    if not coverage["complete"] and (
        not gaps or any("退单" in reason for reason in coverage["reasons"])
    ):
        gaps.append(f"{label}售后待核，{coverage['note']}")
    return gaps


def evaluate_self_funded_campaign_roi(
    session: Session,
    tenant_id: str,
    *,
    campaign_id: str,
    campaign_period: str | tuple[str, str],
    baseline_period: str | tuple[str, str],
    roi_health_line: Decimal | int | None = None,
    t_plus_days: int = 3,
    product_ids: Sequence[int] | None = None,
    customer_ids: Sequence[int] | None = None,
    as_of_date: date | None = None,
) -> CampaignROIReport:
    """自费活动 ROI：T+N 复盘期对比基期日均，确定性 Decimal，零季节系数，缺基期/0成本必锁定。"""
    t_id, _role, _user = _require_rls_context(session, tenant_id)
    cid = _require_text(campaign_id, "campaign_id")
    if isinstance(t_plus_days, bool) or not isinstance(t_plus_days, int) or t_plus_days < 1:
        raise ValueError("t_plus_days 必须是不小于 1 的整数")
    health_line: Decimal | None = None
    if roi_health_line is not None:
        health_line = _require_finite_decimal(roi_health_line, "roi_health_line")
    clean_pids = _validate_optional_int_ids(product_ids, "product_ids")
    clean_cids = _validate_optional_int_ids(customer_ids, "customer_ids")

    campaign_start, campaign_end = _resolve_period_window(campaign_period)
    baseline_start, baseline_end = _resolve_period_window(baseline_period)
    if t_plus_days > 365 or campaign_end >= date.max - timedelta(days=t_plus_days):
        raise ValueError("T+N 复盘期须在有效日历范围内，且不超过 365 天")
    if baseline_end == date.max:
        raise ValueError("基期右端超出有效日历范围")
    review_start = campaign_end + timedelta(days=1)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    cutoff = min(as_of_date or today, today)
    review_end = campaign_end + timedelta(days=t_plus_days)

    campaign_stats = _window_stats(
        session, t_id, "campaign", campaign_start, campaign_end,
        product_ids=clean_pids, customer_ids=clean_cids,
    )
    baseline_stats = _window_stats(
        session, t_id, "baseline", baseline_start, baseline_end,
        product_ids=clean_pids, customer_ids=clean_cids,
    )
    review_stats = _window_stats(
        session, t_id, "review", review_start, review_end,
        product_ids=clean_pids, customer_ids=clean_cids,
    )

    baseline_gaps = _roi_coverage_gaps(session, t_id, baseline_stats, "基期")
    campaign_gaps = _roi_coverage_gaps(session, t_id, campaign_stats, "活动期")
    review_gaps = _roi_coverage_gaps(session, t_id, review_stats, "复盘期")
    gaps = [
        *baseline_gaps,
        *campaign_gaps,
        *review_gaps,
    ]
    if review_end > cutoff:
        gaps.insert(0, f"截至 {cutoff} 尚未到复盘截止日 {review_end}，收益待核。")

    # 跨期红冲侦测：基期/活动期/复盘期任一对窗口出现原单与红冲跨窗错配均锁定
    # （含活动/基期原单在复盘期冲回、早于基期原单在基期/活动/复盘期冲回，Opus P1）
    rev_params: dict[str, Any] = {
        "t": t_id,
        "bs": baseline_start,
        "be": baseline_end,
        "cs": campaign_start,
        "ce": campaign_end,
        "rs": review_start,
        "re": review_end,
        "cutoff": cutoff,
    }
    rev_extra = ""
    if clean_pids is not None:
        rev_params["pids"] = list(clean_pids)
        # 无明细单头红冲在指定 product_ids 时仍须检出，不被 LEFT JOIN 谓词过滤（Fable D P1-1）
        rev_extra += (
            " AND (rl.product_id = ANY(:pids)"
            "      OR NOT EXISTS (SELECT 1 FROM std_sales_order_lines x"
            "                      WHERE x.order_id = rev.order_id"
            "                        AND x.tenant_id = rev.tenant_id))"
        )
    if clean_cids is not None:
        rev_params["cids"] = list(clean_cids)
        rev_extra += (
            " AND (orig.billing_customer_id = ANY(:cids)"
            "      OR orig.delivery_store_id = ANY(:cids)"
            "      OR rev.billing_customer_id = ANY(:cids)"
            "      OR rev.delivery_store_id = ANY(:cids))"
        )
    rev_row = session.execute(
        text(
            "SELECT COUNT(DISTINCT rev.order_id) AS rev_count,"
            " COALESCE(ROUND(SUM(ABS(rl.trade_qty * rl.trade_unit_price_cents))), 0)::BIGINT"
            "   AS rev_cents"
            " FROM std_sales_orders rev"
            " LEFT JOIN std_sales_orders orig ON orig.order_id = rev.original_doc_id"
            "   AND orig.tenant_id = rev.tenant_id"
            " LEFT JOIN std_sales_order_lines rl ON rl.order_id = rev.order_id"
            "   AND rl.tenant_id = rev.tenant_id"
            " WHERE rev.tenant_id = :t AND rev.is_reversal = TRUE AND rev.business_date <= :cutoff"
            "   AND rev.order_status = 'confirmed'"
            "   AND ("
            "     (orig.order_id IS NOT NULL AND orig.order_status = 'confirmed'"
            "      AND orig.business_date BETWEEN :bs AND :be"
            "      AND NOT (rev.business_date BETWEEN :bs AND :be))"
            "     OR (rev.business_date BETWEEN :bs AND :be"
            "         AND (orig.order_id IS NULL OR orig.order_status <> 'confirmed'"
            "              OR NOT (orig.business_date BETWEEN :bs AND :be)))"
            "     OR (orig.order_id IS NOT NULL AND orig.order_status = 'confirmed'"
            "         AND orig.business_date BETWEEN :cs AND :ce"
            "         AND NOT (rev.business_date BETWEEN :cs AND :ce))"
            "     OR (rev.business_date BETWEEN :cs AND :ce"
            "         AND (orig.order_id IS NULL OR orig.order_status <> 'confirmed'"
            "              OR NOT (orig.business_date BETWEEN :cs AND :ce)))"
            "     OR (orig.order_id IS NOT NULL AND orig.order_status = 'confirmed'"
            "         AND orig.business_date BETWEEN :rs AND :re"
            "         AND NOT (rev.business_date BETWEEN :rs AND :re))"
            "     OR (rev.business_date BETWEEN :rs AND :re"
            "         AND (orig.order_id IS NULL OR orig.order_status <> 'confirmed'"
            "              OR NOT (orig.business_date BETWEEN :rs AND :re)))"
            "   )"
            f"{rev_extra}"
        ),
        rev_params,
    ).one()
    cross_rev_count = int(rev_row.rev_count or 0)
    cross_rev_cents = int(rev_row.rev_cents or 0)

    comp_total, advanced_total, _, invalid_rows, null_shared_cnt, fee_count = safe_fee_totals(
        session, t_id, campaign_id=cid
    )
    # 凭证守恒只检查已有分摊，不证明每一笔自费行都已完成审核。
    pending_fees = session.scalar(
        text("""
            SELECT COUNT(*) FROM fin_fee_ledger
            WHERE tenant_id=:t AND campaign_id=:c AND is_shared_ka_fee IS NOT TRUE
              AND (evidence_status IS DISTINCT FROM 'complete'
                   OR NULLIF(BTRIM(voucher_no), '') IS NULL
                   OR COALESCE(voucher_amount_cents, 0) <= 0
              )
        """),
        {"t": t_id, "c": cid},
    )
    investment_verified = bool(fee_count and not invalid_rows and not pending_fees)
    net_investment = advanced_total - comp_total

    # 共同 KA 费用四元组全量披露（垫付 + 确认补偿 + 成本冲减 + 行数，Opus P1）
    shared_row = session.execute(
        text(
            "SELECT COALESCE(SUM(advanced_cents), 0),"
            "       COALESCE(SUM(confirmed_comp_cents), 0),"
            "       COALESCE(SUM(cost_offset_cents), 0),"
            "       COUNT(*)"
            " FROM fin_fee_ledger"
            " WHERE tenant_id = :t AND campaign_id = :c AND is_shared_ka_fee = TRUE"
        ),
        {"t": t_id, "c": cid},
    ).one()
    shared_fee_cents = int(shared_row[0] or 0)
    shared_comp_cents = int(shared_row[1] or 0)
    shared_offset_cents = int(shared_row[2] or 0)
    shared_fee_lines = int(shared_row[3] or 0)

    with localcontext() as ctx:
        ctx.prec = 34
        uplift_net_exact = Decimal(review_stats.net_sales_cents) - (
            baseline_stats.daily_avg_net_sales_cents * review_stats.days
        )
        uplift_gp_exact = Decimal(review_stats.gross_profit_cents) - (
            baseline_stats.daily_avg_gross_profit_cents * review_stats.days
        )
        uplift_net = _round_cents(uplift_net_exact)
        uplift_gp = _round_cents(uplift_gp_exact)

    missing_total = (
        campaign_stats.missing_cost_line_count
        + baseline_stats.missing_cost_line_count
        + review_stats.missing_cost_line_count
    )
    zero_cost_total = (
        campaign_stats.zero_cost_line_count
        + baseline_stats.zero_cost_line_count
        + review_stats.zero_cost_line_count
    )

    campaign_zero_verified = (
        (campaign_stats.order_count == 0 or campaign_stats.line_count == 0)
        and not campaign_gaps
    )
    empty_windows = [
        w
        for w, w_gaps in (
            (campaign_stats, campaign_gaps),
            (baseline_stats, baseline_gaps),
            (review_stats, review_gaps),
        )
        if (w.order_count == 0 or w.line_count == 0)
        and (
            w is baseline_stats
            or (w is campaign_stats and bool(w_gaps))
            or (w is review_stats and bool(w_gaps) and review_end <= cutoff)
        )
    ]
    baseline_empty = baseline_stats.order_count == 0 or baseline_stats.line_count == 0
    campaign_baseline_overlap = campaign_start <= baseline_end and campaign_end >= baseline_start
    review_baseline_overlap = review_start <= baseline_end and review_end >= baseline_start

    roi: Decimal | None = None
    if baseline_empty:
        health_status = "not_computable_missing_baseline"
    elif empty_windows:
        health_status = "not_computable_empty_window"
    elif missing_total > 0:
        health_status = "not_computable_missing_cost"
    elif cross_rev_count > 0:
        health_status = "not_computable_post_review_reversal"
    elif campaign_baseline_overlap or review_baseline_overlap:
        health_status = "not_computable_overlapping_baseline"
    elif not fee_count:
        health_status = "not_computable_missing_campaign_fees"
    elif clean_pids is None and clean_cids is None:
        health_status = "not_computable_missing_scope"
    elif not investment_verified:
        health_status = "not_computable_unverified_fees"
    elif net_investment <= 0:
        health_status = "not_computable_nonpositive_net_investment"
    elif review_end > cutoff:
        health_status = "not_computable_review_not_due"
    elif gaps:
        health_status = "not_computable_incomplete_coverage"
    else:
        # 使用精确 Decimal 增量计算 ROI，避免提前取整误差（Opus P2-7 + localcontext Fable P2-10）
        with localcontext() as ctx:
            ctx.prec = 34
            roi = uplift_gp_exact / Decimal(net_investment)
        if health_line is None:
            health_status = "unconfigured_threshold"
        elif roi >= health_line:
            health_status = "healthy"
        else:
            health_status = "below_health_line"

    disclosures: list[str] = [
        "严禁主观季节系数：seasonal_factor_applied=False，恒不施加任何季节调整",
        f"is_shared_ka_fee=True 的 {shared_fee_lines} 行共同 KA 费用（垫付 {shared_fee_cents} 分、"
        f"补偿 {shared_comp_cents} 分、冲减 {shared_offset_cents} 分）完全隔离进披露桶，绝不硬摊",
        (f"自费净投入 = 非共享行垫付 {advanced_total} − 确认补偿 {comp_total} = {net_investment} 分"
         if investment_verified else "自费净投入待核，暂不核定活动投产。"),
        *gaps,
        f"T+{t_plus_days} 复盘期 {review_start} ~ {review_end} 对比基期日均表现",
    ]
    if clean_pids is None and clean_cids is None:
        disclosures.append("未限定活动商品/客户范围，仅展示全公司同期变化，不能据此评价活动投产。")
    else:
        disclosures.append(
            f"活动范围限定：product_ids={clean_pids}, customer_ids={clean_cids}"
            "（已扣同窗红冲与同窗退货）"
        )
    if pending_fees:
        disclosures.append(f"{pending_fees} 行自担费用待核、过期或缺有效凭证，ROI 待核。")
    if not fee_count:
        disclosures.append("未找到该活动绑定的自担费用，请核对申报时填写的活动 ID。")
    if invalid_rows:
        disclosures.append(f"{invalid_rows} 行费用凭证失衡或补偿冲突，已剔除待核补偿并锁定 ROI。")
    disclosures.append("前后期对照不证明变化由活动引起。仅扣已确认红冲，待确认红冲未冲减。")
    if null_shared_cnt > 0:
        disclosures.append(
            f"存在 {null_shared_cnt} 行 is_shared_ka_fee 为 NULL 的台账，"
            "保守按非共享计入净投入并披露"
        )
    for w in empty_windows:
        disclosures.append(
            f"窗口 {w.label}（{w.start_date}~{w.end_date}，{w.days} 天）无有效订单明细，"
            "ROI 已锁定绝不假算"
        )
    if campaign_zero_verified:
        disclosures.append(
            f"活动期（{campaign_start}~{campaign_end}）经逐日覆盖证实无有效订单（真实零销售）"
        )
    if missing_total > 0:
        affected = (
            campaign_stats.affected_net_sales_cents
            + baseline_stats.affected_net_sales_cents
            + review_stats.affected_net_sales_cents
        )
        disclosures.append(
            f"缺有效成本行（含 0 成本占位 {zero_cost_total} 行）共 {missing_total} 行"
            f"（涉及销售额 {affected} 分），绝不按 0 补齐，ROI 已锁定"
        )
    if cross_rev_count > 0:
        disclosures.append(
            f"发现 {cross_rev_count} 张跨期/跨窗口红冲单（涉及红冲额 {cross_rev_cents} 分）"
            "冲回基期/活动期/复盘期原单，ROI 已锁定防高估"
        )
    if campaign_baseline_overlap:
        disclosures.append("活动期与基期存在时间重叠，增量失真，ROI 已锁定")
    if review_baseline_overlap:
        disclosures.append("复盘期与基期存在时间重叠，增量失真，ROI 已锁定")
    if roi is not None:
        disclosures.append(
            f"ROI = 精确毛利增量 {uplift_gp_exact} ÷ 自费净投入 {net_investment} = {roi}"
        )

    return CampaignROIReport(
        tenant_id=t_id,
        campaign_id=cid,
        campaign_period=f"{campaign_start}..{campaign_end}",
        baseline_period=f"{baseline_start}..{baseline_end}",
        t_plus_days=t_plus_days,
        seasonal_factor_applied=False,
        campaign=campaign_stats,
        baseline=baseline_stats,
        review=review_stats,
        missing_cost_line_count=missing_total,
        zero_cost_line_count=zero_cost_total,
        cross_period_reversal_count=cross_rev_count,
        cross_period_reversal_cents=cross_rev_cents,
        self_funded_advanced_cents=advanced_total,
        self_funded_confirmed_comp_cents=comp_total,
        self_funded_net_investment_cents=net_investment,
        unallocated_shared_ka_fee_cents=shared_fee_cents,
        unallocated_shared_ka_comp_cents=shared_comp_cents,
        unallocated_shared_ka_offset_cents=shared_offset_cents,
        shared_ka_fee_line_count=shared_fee_lines,
        null_shared_flag_line_count=null_shared_cnt,
        coverage_gaps=tuple(gaps),
        as_of_date=cutoff,
        investment_verified=investment_verified,
        review_uplift_net_sales_cents=uplift_net,
        review_uplift_gross_profit_cents=uplift_gp,
        roi=roi,
        roi_health_line=health_line,
        health_status=health_status,
        disclosures=tuple(disclosures),
    )


# ---------------------------------------------------------------- 7) Wave 1 补全


_POLICY_INVOICE_DISCOUNT_KINDS: tuple[str, ...] = (
    "prior_discount_pool_redemption",
    "current_order_price_support",
    "free_gift_bundle",
    "source_unverified",
)


@dataclass(frozen=True)
class GiftBundleLineInput:
    """搭赠组合中的单条商品行输入（主品或赠品）。"""

    line_ref: str
    sku: str
    base_qty: Decimal
    unit_cost_cents: int
    is_free_gift: bool = False
    revenue_cents: int = 0


@dataclass(frozen=True)
class GiftBundleAllocationItem:
    """单行搭赠成本分摊结果（严格守恒到分）。"""

    line_ref: str
    sku: str
    is_free_gift: bool
    base_qty: Decimal
    raw_cost_cents: int
    allocated_cost_cents: int
    effective_unit_cost_cents: int
    revenue_cents: int
    line_margin_cents: int


@dataclass(frozen=True)
class GiftBundleCostAllocation:
    """搭赠成本分摊总览：SUM(allocated_cost_cents) 恒等于 total_bundle_cost_cents（零尾差）。"""

    bundle_ref: str
    allocation_basis: str  # "base_qty" | "raw_cost"
    total_revenue_cents: int
    total_bundle_cost_cents: int
    total_allocated_cost_cents: int
    bundle_gross_margin_cents: int
    exact_zero_error: bool
    items: tuple[GiftBundleAllocationItem, ...]
    disclosures: tuple[str, ...]


def allocate_gift_bundle_cost(
    bundle_ref: str,
    lines: Sequence[GiftBundleLineInput],
    *,
    allocation_basis: str = "base_qty",
) -> GiftBundleCostAllocation:
    """按基础数量或原始账面成本分摊「买赠/搭赠」总成本，最大余数法保证零尾差守恒。"""
    ref = _require_text(bundle_ref, "bundle_ref")
    basis = _require_choice(allocation_basis, ("base_qty", "raw_cost"), "allocation_basis")
    if not lines:
        raise ValueError("lines 不能为空")

    raw_costs: list[int] = []
    weights: list[Decimal] = []
    total_rev = 0
    has_gift = False
    for idx, ln in enumerate(lines):
        _require_text(ln.line_ref, f"lines[{idx}].line_ref")
        _require_text(ln.sku, f"lines[{idx}].sku")
        qty = _require_finite_decimal(ln.base_qty, f"lines[{idx}].base_qty")
        if qty <= 0:
            raise ValueError(f"lines[{idx}].base_qty 必须 > 0（缺量/负量拒算）")
        cost = _require_money(ln.unit_cost_cents, f"lines[{idx}].unit_cost_cents")
        if cost <= 0:
            raise ValueError(
                f"lines[{idx}].unit_cost_cents 必须 > 0（缺成本或 0 成本占位行严禁补 0 分摊）"
            )
        rev = _require_money(ln.revenue_cents, f"lines[{idx}].revenue_cents")
        if ln.is_free_gift:
            has_gift = True
        exact_raw = qty * Decimal(cost)
        raw_c = _round_cents(exact_raw)
        raw_costs.append(raw_c)
        weights.append(qty if basis == "base_qty" else exact_raw)
        total_rev += rev

    total_cost = sum(raw_costs)
    total_weight = sum(weights, Decimal("0"))
    if total_weight <= 0:
        raise ValueError("分摊权重合计必须 > 0")

    # 最大余数法（Hamilton / Largest Remainder）保证整数分精确守恒
    with localcontext() as ctx:
        ctx.prec = 28
        exact_shares = [Decimal(total_cost) * w / total_weight for w in weights]
    floors = [int(s) for s in exact_shares]
    remainder = total_cost - sum(floors)
    order = sorted(
        range(len(lines)),
        key=lambda i: (-(exact_shares[i] - Decimal(floors[i])), i),
    )
    allocated = list(floors)
    for pos in range(remainder):
        allocated[order[pos]] += 1

    out_items: list[GiftBundleAllocationItem] = []
    for ln, raw_c, alloc_c in zip(lines, raw_costs, allocated, strict=True):
        eff_unit = _round_cents(Decimal(alloc_c) / ln.base_qty)
        out_items.append(
            GiftBundleAllocationItem(
                line_ref=ln.line_ref.strip(),
                sku=ln.sku.strip(),
                is_free_gift=ln.is_free_gift,
                base_qty=ln.base_qty,
                raw_cost_cents=raw_c,
                allocated_cost_cents=alloc_c,
                effective_unit_cost_cents=eff_unit,
                revenue_cents=ln.revenue_cents,
                line_margin_cents=ln.revenue_cents - alloc_c,
            )
        )

    disclosures: list[str] = [
        f"搭赠组合 {ref} 共 {len(lines)} 行按 {basis} 精确分摊总成本 {total_cost} 分（零尾差守恒）",
        "分摊后严禁再按赠品原成本单独入账，防止重复扣减成本",
    ]
    if not has_gift:
        disclosures.append("组合中未标记 is_free_gift=True 的赠品行，已按标准组合口径分摊")

    alloc_sum = sum(x.allocated_cost_cents for x in out_items)
    return GiftBundleCostAllocation(
        bundle_ref=ref,
        allocation_basis=basis,
        total_revenue_cents=total_rev,
        total_bundle_cost_cents=total_cost,
        total_allocated_cost_cents=alloc_sum,
        bundle_gross_margin_cents=total_rev - alloc_sum,
        exact_zero_error=(alloc_sum == total_cost),
        items=tuple(out_items),
        disclosures=tuple(disclosures),
    )


@dataclass(frozen=True)
class MonthlyRebateAccrual:
    """月返计提结果（带财务签认版本假设，应计未到账严禁提前计入毛利二）。"""

    brand: str
    period: str
    base_amount_cents: int
    base_caliber: str  # "net_purchase" | "net_sales"
    accrual_rate: Decimal
    rate_version: str
    signoff_owner: str
    evidence_ref: str
    accrual_cents: int
    lifecycle_state: str  # 恒为 "accrued"
    booked_to_gross_profit_two: bool  # 恒为 False（未到账/未对账绝不提前计入毛利二）
    disclosures: tuple[str, ...]


def compute_monthly_rebate_accrual(
    *,
    brand: str,
    period: str,
    base_amount_cents: int,
    accrual_rate: Decimal,
    rate_version: str,
    signoff_owner: str,
    evidence_ref: str,
    base_caliber: str = "net_purchase",
) -> MonthlyRebateAccrual:
    """按财务签认的带版本应计率计算月返计提额，严禁默认猜返点或提前入毛利二。"""
    br = _require_text(brand, "brand")
    norm_period = _normalize_month_period(period)
    base_amt = _require_money(base_amount_cents, "base_amount_cents")
    if base_amt <= 0:
        raise ValueError("base_amount_cents 必须 > 0（零基数不计提月返）")
    cal = _require_choice(base_caliber, ("net_purchase", "net_sales"), "base_caliber")
    rate = _require_finite_decimal(accrual_rate, "accrual_rate")
    if rate <= Decimal("0") or rate >= Decimal("1"):
        raise ValueError(f"accrual_rate 必须在 (0, 1) 之间，收到 {rate}")
    ver = _require_text(rate_version, "rate_version")
    owner = _require_text(signoff_owner, "signoff_owner")
    ev_ref = _require_text(evidence_ref, "evidence_ref")

    accrual_cents = _round_cents(Decimal(base_amt) * rate)
    disclosures = (
        f"月返计提使用财务签认假设（版本 {ver}，签认人 {owner}，依据 {ev_ref}），"
        f"基数口径={cal}，应计率={rate}",
        "本项为应计未到账返利（lifecycle_state=accrued），到账核销前严禁提前计入已实现毛利二",
    )
    return MonthlyRebateAccrual(
        brand=br,
        period=norm_period,
        base_amount_cents=base_amt,
        base_caliber=cal,
        accrual_rate=rate,
        rate_version=ver,
        signoff_owner=owner,
        evidence_ref=ev_ref,
        accrual_cents=accrual_cents,
        lifecycle_state="accrued",
        booked_to_gross_profit_two=False,
        disclosures=disclosures,
    )


def classify_policy_invoice_discount(
    policy_details: Mapping[str, Any] | None,
) -> tuple[str, str]:
    """将票折语义下沉至单条 Policy 记录判定，未显式声明一律挂 source_unverified。

    返回 `(discount_kind, disclosure)`，覆盖 V2.0 §3.3.2 全部四类语义：
    - `prior_discount_pool_redemption`（往期折让池兑现）
    - `current_order_price_support`（当单价格支持）
    - `free_gift_bundle`（搭赠成本分摊）
    - `source_unverified`（来源未核，挂待核绝不自动冲成本）
    """
    if not isinstance(policy_details, Mapping):
        return (
            "source_unverified",
            "政策明细为空，票折语义默认挂 source_unverified（待财务核认，不自动冲减当单成本）",
        )
    raw_kind = str(
        policy_details.get("invoice_discount_kind")
        or policy_details.get("invoice_discount_type")
        or ""
    ).strip()
    raw_gift_flag = policy_details.get("is_free_gift_bundle")
    is_gift_bundle = raw_gift_flag is True or (
        isinstance(raw_gift_flag, str) and raw_gift_flag.strip().lower() == "true"
    )
    if is_gift_bundle and raw_kind and raw_kind != "free_gift_bundle":
        return (
            "source_unverified",
            f"政策同时声明 is_free_gift_bundle=true 与互斥票折语义 {raw_kind!r}，"
            "按冲突待核挂 source_unverified 严禁自动冲减成本",
        )
    if raw_kind in _POLICY_INVOICE_DISCOUNT_KINDS:
        return (
            raw_kind,
            f"已按单条 Policy 记录显式声明识别票折语义为 {raw_kind}",
        )
    if is_gift_bundle:
        return (
            "free_gift_bundle",
            "政策标记为搭赠组合（free_gift_bundle），需走搭赠成本分摊而非直接扣减单品进价",
        )
    return (
        "source_unverified",
        f"政策未声明合法票折语义（收到 {raw_kind or '空'}），"
        "挂 source_unverified 严禁自动反算净成本",
    )

