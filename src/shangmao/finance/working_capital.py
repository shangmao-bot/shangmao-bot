"""经营资金占用、应收账龄分档与应付到期节奏纯确定性核算引擎（WO-55）。

设计铁律：
1. 零反向依赖 shangmao.api.*，严格只读 PostgreSQL SQL 聚合，金额全程整数分 cents；
2. 严守三态（NULL 待核 != 显式 0）：缺账龄/缺应付/缺库存成本/存在负库存均显式标待核并披露缺口；
3. 统一单快照日核算（<= as_of 最新全量快照日），杜绝逐户跨日拼凑导致已结清旧欠款复活；
4. 应付/预付独立毛额（payable >= 0, prepayment >= 0, balance = payable - prepayment），
   滚动五档到期合计严格勾稽 payable（绝不用预付款冲减到期付款压力）；
5. 最小经营单元穿透（店 / 人 / 品 / 渠道 / 经营单元）只做真实归属、绝不伪分摊，
   分别验证库存、应收、应付、预付四分量各自满足「Σ可归属 + 共享/公共池 == 公司总盘」。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import FINANCE_ROLES

_VALID_UNIT_DIMS = frozenset({"store", "rep", "product", "channel", "unit"})


def _parse_as_of(as_of_date: date | str) -> date:
    if isinstance(as_of_date, date):
        return as_of_date
    return date.fromisoformat(str(as_of_date)[:10])


def _require_finance_role(role: str) -> None:
    if role not in FINANCE_ROLES:
        raise PermissionError(f"角色 {role!r} 无权访问应付账款与经营资金占用核算")


def _select_latest_snapshot_date(
    session: Session,
    table: str,
    tenant_id: str,
    as_of: date,
) -> tuple[date | None, str | None]:
    """优先取 <= as_of 最新含 full 的快照日，否则退回最新 partial 快照日；同日混用返回 mixed。"""
    full_dt = session.scalar(
        text(
            f"SELECT MAX(snapshot_date) FROM {table}"
            " WHERE tenant_id = :t AND snapshot_date <= :as_of"
            "   AND snapshot_scope = 'full'"
        ),
        {"t": tenant_id, "as_of": as_of},
    )
    snap_dt = full_dt
    if snap_dt is None:
        snap_dt = session.scalar(
            text(
                f"SELECT MAX(snapshot_date) FROM {table}"
                " WHERE tenant_id = :t AND snapshot_date <= :as_of"
            ),
            {"t": tenant_id, "as_of": as_of},
        )
    if snap_dt is None:
        return None, None
    scopes = {
        str(s or "full").strip().lower()
        for s in session.scalars(
            text(
                f"SELECT DISTINCT snapshot_scope FROM {table}"
                " WHERE tenant_id = :t AND snapshot_date = :sd"
            ),
            {"t": tenant_id, "sd": snap_dt},
        ).all()
    }
    if len(scopes) > 1:
        return snap_dt, "mixed"
    only_scope = next(iter(scopes), "partial")
    return snap_dt, ("full" if only_scope == "full" else "partial")


def compute_ar_aging(
    session: Session,
    tenant_id: str,
    as_of_date: date | str,
    *,
    role: str = "finance",
) -> dict[str, Any]:
    """确定性核算公司应收净额、自然账龄四档（含未知档与贷方预收）与合同逾期分档。"""
    _require_finance_role(role)
    as_of = _parse_as_of(as_of_date)
    snap_dt, snap_scope = _select_latest_snapshot_date(
        session, "std_ar_snapshots", tenant_id, as_of
    )
    if snap_dt is None:
        return {
            "snapshot_date": None,
            "snapshot_scope": None,
            "balance_status": "missing",
            "aging_status": "missing",
            "overdue_status": "missing",
            "row_count": 0,
            "ar_net_balance_cents": None,
            "ar_gross_debit_cents": None,
            "ar_credit_balance_cents": None,
            "natural_aging": None,
            "verified_aging_subtotal": None,
            "pending_aging_row_count": 0,
            "conflict_aging_row_count": 0,
            "pending_aging_balance_cents": 0,
            "contract_overdue": None,
            "verified_overdue_subtotal": None,
            "pending_overdue_row_count": 0,
            "conflict_overdue_row_count": 0,
            "disclosures": ["尚未导入客户应收快照表，应收余额与账龄保持待核"],
        }

    scope_clause = "" if snap_scope == "mixed" else "AND a.snapshot_scope = :scope"
    query_params: dict[str, Any] = {"t": tenant_id, "sd": snap_dt}
    if snap_scope != "mixed":
        query_params["scope"] = snap_scope
    rows = (
        session.execute(
            text(
                f"""
                SELECT a.customer_id,
                       a.balance_cents,
                       a.bucket_0_30_cents,
                       a.bucket_31_60_cents,
                       a.bucket_61_90_cents,
                       a.bucket_91_plus_cents,
                       a.bucket_unknown_cents,
                       a.credit_balance_cents,
                       a.overdue_1_30_cents,
                       a.overdue_31_60_cents,
                       a.overdue_61_plus_cents,
                       a.overdue_unknown_cents,
                       a.aging_source,
                       a.overdue_source
                FROM std_ar_snapshots a
                WHERE a.tenant_id = :t
                  AND a.snapshot_date = :sd
                  {scope_clause}
                """
            ),
            query_params,
        )
        .mappings()
        .all()
    )

    ar_net = 0
    ar_gross_debit = 0
    ar_neg_bal_abs = 0

    b0 = b1 = b2 = b3 = bu = cred = 0
    aging_ok_cnt = 0
    aging_pending_cnt = 0
    aging_conflict_cnt = 0
    aging_pending_bal = 0

    ov1 = ov2 = ov3 = ovu = 0
    ov_ok_cnt = 0
    ov_pending_cnt = 0
    ov_conflict_cnt = 0

    for r in rows:
        bal = int(r["balance_cents"] or 0)
        ar_net += bal
        if bal > 0:
            ar_gross_debit += bal
        elif bal < 0:
            ar_neg_bal_abs += -bal

        asrc = str(r["aging_source"] or "missing")
        aging_cols = (
            r["bucket_0_30_cents"],
            r["bucket_31_60_cents"],
            r["bucket_61_90_cents"],
            r["bucket_91_plus_cents"],
            r["bucket_unknown_cents"],
            r["credit_balance_cents"],
        )
        if asrc == "erp_native":
            if all(v is not None for v in aging_cols):
                aging_ok_cnt += 1
                b0 += int(aging_cols[0])
                b1 += int(aging_cols[1])
                b2 += int(aging_cols[2])
                b3 += int(aging_cols[3])
                bu += int(aging_cols[4])
                cred += int(aging_cols[5])
            else:
                aging_conflict_cnt += 1
                aging_pending_bal += bal
        elif asrc == "conflict":
            aging_conflict_cnt += 1
            aging_pending_bal += bal
        else:
            aging_pending_cnt += 1
            aging_pending_bal += bal

        osrc = str(r["overdue_source"] or "missing")
        ov_cols = (
            r["overdue_1_30_cents"],
            r["overdue_31_60_cents"],
            r["overdue_61_plus_cents"],
            r["overdue_unknown_cents"],
        )
        if osrc in ("erp_native", "term_derived"):
            if all(v is not None for v in ov_cols):
                ov_ok_cnt += 1
                ov1 += int(ov_cols[0])
                ov2 += int(ov_cols[1])
                ov3 += int(ov_cols[2])
                ovu += int(ov_cols[3])
            else:
                ov_conflict_cnt += 1
        elif osrc == "conflict":
            ov_conflict_cnt += 1
        else:
            ov_pending_cnt += 1

    row_cnt = len(rows)
    disclosures: list[str] = []
    balance_status = "ready" if snap_scope == "full" else "partial_scope"
    if snap_scope == "mixed":
        disclosures.append(
            f"截至 {snap_dt.isoformat()} 同一快照日同时存在 full 与 partial 应收记录，"
            "已全量纳入避免静默遗漏，但公司应收总盘按局部范围（partial_scope）标待核"
        )
    elif snap_scope != "full":
        disclosures.append(
            f"截至 {snap_dt.isoformat()} 仅有局部范围（partial）应收快照，公司应收总盘不完整"
        )

    if row_cnt == 0:
        aging_status = "missing"
    elif aging_ok_cnt == row_cnt and snap_scope == "full":
        aging_status = "ready"
    elif aging_conflict_cnt > 0 and aging_ok_cnt == 0:
        aging_status = "conflict"
    elif aging_ok_cnt > 0:
        aging_status = "partial"
    else:
        aging_status = "pending"

    if row_cnt == 0:
        overdue_status = "missing"
    elif ov_ok_cnt == row_cnt and snap_scope == "full":
        overdue_status = "ready"
    elif ov_conflict_cnt > 0 and ov_ok_cnt == 0:
        overdue_status = "conflict"
    elif ov_ok_cnt > 0:
        overdue_status = "partial"
    else:
        overdue_status = "pending"

    aging_payload = {
        "bucket_0_30_cents": b0,
        "bucket_31_60_cents": b1,
        "bucket_61_90_cents": b2,
        "bucket_91_plus_cents": b3,
        "bucket_unknown_cents": bu,
        "credit_balance_cents": cred,
        "reconciled_net_cents": b0 + b1 + b2 + b3 + bu - cred,
    }
    if aging_status == "ready" and aging_payload["reconciled_net_cents"] != ar_net:
        aging_status = "conflict"
        disclosures.append("自然账龄四档汇总与应收净余额存在分差，账龄结果转待核")

    overdue_total = ov1 + ov2 + ov3
    not_due_cents = max(0, ar_net - overdue_total - ovu) if ar_net >= 0 else 0
    overdue_payload = {
        "not_due_cents": not_due_cents,
        "overdue_1_30_cents": ov1,
        "overdue_31_60_cents": ov2,
        "overdue_61_plus_cents": ov3,
        "overdue_unknown_cents": ovu,
        "overdue_total_cents": overdue_total,
    }

    if aging_status == "pending":
        disclosures.append(
            f"截至 {snap_dt.isoformat()} 共 {row_cnt} 家客户应收余额已核，"
            "但缺少 ERP 原生账龄分档，账龄保持待核"
        )
    elif aging_status in ("partial", "conflict"):
        disclosures.append(
            f"账龄分档存在 {aging_pending_cnt} 户缺失、{aging_conflict_cnt} 户勾稽冲突，"
            "全盘账龄标待核，仅展示已核分项小计"
        )

    if overdue_status == "pending":
        disclosures.append("缺少 ERP 原生合同逾期分档，合同逾期口径保持待核")
    elif overdue_status in ("partial", "conflict"):
        disclosures.append(
            f"合同逾期存在 {ov_pending_cnt} 户缺失、{ov_conflict_cnt} 户冲突，全盘逾期标待核"
        )

    return {
        "snapshot_date": snap_dt.isoformat(),
        "snapshot_scope": snap_scope,
        "balance_status": balance_status,
        "aging_status": aging_status,
        "overdue_status": overdue_status,
        "row_count": row_cnt,
        "ar_net_balance_cents": ar_net,
        "ar_gross_debit_cents": ar_gross_debit,
        "ar_credit_balance_cents": cred if aging_status == "ready" else ar_neg_bal_abs,
        "natural_aging": aging_payload if aging_status == "ready" else None,
        "verified_aging_subtotal": aging_payload if aging_ok_cnt > 0 else None,
        "pending_aging_row_count": aging_pending_cnt,
        "conflict_aging_row_count": aging_conflict_cnt,
        "pending_aging_balance_cents": aging_pending_bal,
        "contract_overdue": overdue_payload if overdue_status == "ready" else None,
        "verified_overdue_subtotal": overdue_payload if ov_ok_cnt > 0 else None,
        "pending_overdue_row_count": ov_pending_cnt,
        "conflict_overdue_row_count": ov_conflict_cnt,
        "disclosures": disclosures,
    }


def compute_ap_maturity(
    session: Session,
    tenant_id: str,
    as_of_date: date | str,
    *,
    role: str = "finance",
) -> dict[str, Any]:
    """确定性核算供应商应付、预付独立毛额与滚动五档到期节奏（仅 boss/finance/admin）。"""
    _require_finance_role(role)
    as_of = _parse_as_of(as_of_date)
    snap_dt, snap_scope = _select_latest_snapshot_date(
        session, "std_ap_snapshots", tenant_id, as_of
    )
    if snap_dt is None:
        return {
            "snapshot_date": None,
            "snapshot_scope": None,
            "balance_status": "missing",
            "gross_status": "missing",
            "maturity_status": "missing",
            "row_count": 0,
            "ap_net_balance_cents": None,
            "payable_total_cents": None,
            "prepayment_total_cents": None,
            "verified_payable_subtotal_cents": None,
            "verified_prepayment_subtotal_cents": None,
            "maturity": None,
            "verified_maturity_subtotal": None,
            "pending_maturity_row_count": 0,
            "conflict_maturity_row_count": 0,
            "suppliers": [],
            "alerts": [],
            "disclosures": ["尚未导入供应商应付快照表，应付到期与净经营资金占用保持待核"],
        }

    ap_scope_clause = "" if snap_scope == "mixed" else "AND snapshot_scope = :scope"
    ap_params: dict[str, Any] = {"t": tenant_id, "sd": snap_dt}
    if snap_scope != "mixed":
        ap_params["scope"] = snap_scope
    rows = (
        session.execute(
            text(
                f"""
                SELECT supplier_code,
                       supplier_name,
                       party_key,
                       brand_code,
                       balance_cents,
                       payable_cents,
                       prepayment_cents,
                       overdue_cents,
                       due_7d_cents,
                       due_30d_cents,
                       due_later_cents,
                       due_unknown_cents,
                       maturity_source
                FROM std_ap_snapshots
                WHERE tenant_id = :t
                  AND snapshot_date = :sd
                  {ap_scope_clause}
                ORDER BY COALESCE(payable_cents, GREATEST(balance_cents, 0)) DESC,
                         supplier_code ASC
                """
            ),
            ap_params,
        )
        .mappings()
        .all()
    )

    ap_net = 0
    pay_sum = 0
    pre_sum = 0
    gross_ok_cnt = 0

    d_ov = d_7 = d_30 = d_later = d_unk = 0
    mat_ok_cnt = 0
    mat_pending_cnt = 0
    mat_conflict_cnt = 0

    suppliers: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []

    for r in rows:
        bal = int(r["balance_cents"] or 0)
        ap_net += bal
        pay = int(r["payable_cents"]) if r["payable_cents"] is not None else None
        pre = int(r["prepayment_cents"]) if r["prepayment_cents"] is not None else None
        if pay is not None and pre is not None:
            gross_ok_cnt += 1
            pay_sum += pay
            pre_sum += pre

        msrc = str(r["maturity_source"] or "missing")
        r_ov = int(r["overdue_cents"]) if r["overdue_cents"] is not None else None
        r_7 = int(r["due_7d_cents"]) if r["due_7d_cents"] is not None else None
        r_30 = int(r["due_30d_cents"]) if r["due_30d_cents"] is not None else None
        r_later = int(r["due_later_cents"]) if r["due_later_cents"] is not None else None
        r_unk = int(r["due_unknown_cents"]) if r["due_unknown_cents"] is not None else None

        if msrc == "erp_native":
            mat_ok_cnt += 1
            d_ov += r_ov or 0
            d_7 += r_7 or 0
            d_30 += r_30 or 0
            d_later += r_later or 0
            d_unk += r_unk or 0
        elif msrc == "conflict":
            mat_conflict_cnt += 1
        else:
            mat_pending_cnt += 1

        sup_name = str(r["supplier_name"])
        sup_code = str(r["supplier_code"])
        suppliers.append(
            {
                "supplier_code": sup_code,
                "supplier_name": sup_name,
                "brand_code": str(r["brand_code"]) if r["brand_code"] else None,
                "party_key": str(r["party_key"]) if r["party_key"] else None,
                "ap_net_balance_cents": bal,
                "payable_cents": pay,
                "prepayment_cents": pre,
                "overdue_cents": r_ov,
                "due_7d_cents": r_7,
                "due_30d_cents": r_30,
                "due_later_cents": r_later,
                "due_unknown_cents": r_unk,
                "maturity_source": msrc,
            }
        )

        if msrc == "erp_native" and (r_ov or 0) > 0:
            alerts.append(
                {
                    "severity": "critical",
                    "code": "ap_overdue",
                    "supplier_code": sup_code,
                    "supplier_name": sup_name,
                    "amount_cents": r_ov,
                    "title": f"供应商 {sup_name} 存在已逾期应付",
                    "action_hint": "优先核实付款安排，避免断供或影响厂家返利资格",
                }
            )
        if msrc == "erp_native" and (r_7 or 0) > 0:
            alerts.append(
                {
                    "severity": "high",
                    "code": "ap_due_7d",
                    "supplier_code": sup_code,
                    "supplier_name": sup_name,
                    "amount_cents": r_7,
                    "title": f"供应商 {sup_name} 未来 0-7 天到期应付",
                    "action_hint": "核对本周可回款现金与备付资金节奏",
                }
            )
        if msrc == "conflict":
            alerts.append(
                {
                    "severity": "warn",
                    "code": "ap_conflict",
                    "supplier_code": sup_code,
                    "supplier_name": sup_name,
                    "amount_cents": bal,
                    "title": f"供应商 {sup_name} 应付毛额或到期分档勾稽异常",
                    "action_hint": "核对原表应付/预付与五档到期合计数",
                }
            )

    row_cnt = len(rows)
    disclosures: list[str] = []
    balance_status = "ready" if snap_scope == "full" else "partial_scope"
    if snap_scope == "mixed":
        disclosures.append(
            f"截至 {snap_dt.isoformat()} 同一快照日同时存在 full 与 partial 应付记录，"
            "已全量纳入避免静默遗漏，但公司应付总盘按局部范围（partial_scope）标待核"
        )
    elif snap_scope != "full":
        disclosures.append(
            f"截至 {snap_dt.isoformat()} 仅有局部范围（partial）应付快照，公司应付总盘不完整"
        )

    if row_cnt == 0:
        gross_status = "missing"
    elif gross_ok_cnt == row_cnt and snap_scope == "full":
        gross_status = "ready"
    elif gross_ok_cnt > 0:
        gross_status = "partial"
    else:
        gross_status = "pending"

    if row_cnt == 0:
        maturity_status = "missing"
    elif mat_ok_cnt == row_cnt and snap_scope == "full":
        maturity_status = "ready"
    elif mat_conflict_cnt > 0 and mat_ok_cnt == 0:
        maturity_status = "conflict"
    elif mat_ok_cnt > 0:
        maturity_status = "partial"
    else:
        maturity_status = "pending"

    mat_payload = {
        "overdue_cents": d_ov,
        "due_7d_cents": d_7,
        "due_30d_cents": d_30,
        "due_later_cents": d_later,
        "due_unknown_cents": d_unk,
        "payable_reconciled_cents": d_ov + d_7 + d_30 + d_later + d_unk,
    }
    if maturity_status == "ready" and (
        gross_status != "ready" or mat_payload["payable_reconciled_cents"] != pay_sum
    ):
        maturity_status = "conflict"
        disclosures.append("应付五档到期之和与应付毛额存在分差，到期节奏转待核")

    if gross_status != "ready":
        disclosures.append(
            f"共 {row_cnt - gross_ok_cnt} 家供应商缺少应付/预付独立毛额"
            "（严禁用负余额倒推预付），毛额标待核"
        )
    if maturity_status == "pending":
        disclosures.append("供应商应付快照缺少到期分档，五档到期节奏标待核")
    elif maturity_status in ("partial", "conflict"):
        disclosures.append(
            f"应付到期存在 {mat_pending_cnt} 家缺失、{mat_conflict_cnt} 家勾稽冲突，全盘到期标待核"
        )
    if d_unk > 0:
        disclosures.append("存在缺到期日的应付余额，已单列「缺到期日待核」，严禁并入 31 天以上")

    # 告警按危急度排序（先已逾期、再 0-7 天集中到期、再勾稽冲突）
    sev_rank = {"critical": 0, "high": 1, "warn": 2}
    alerts.sort(key=lambda x: (sev_rank.get(x["severity"], 9), -(x["amount_cents"] or 0)))

    return {
        "snapshot_date": snap_dt.isoformat(),
        "snapshot_scope": snap_scope,
        "balance_status": balance_status,
        "gross_status": gross_status,
        "maturity_status": maturity_status,
        "row_count": row_cnt,
        "ap_net_balance_cents": ap_net,
        "payable_total_cents": pay_sum if gross_status == "ready" else None,
        "prepayment_total_cents": pre_sum if gross_status == "ready" else None,
        "verified_payable_subtotal_cents": pay_sum if gross_ok_cnt > 0 else None,
        "verified_prepayment_subtotal_cents": pre_sum if gross_ok_cnt > 0 else None,
        "maturity": mat_payload if maturity_status == "ready" else None,
        "verified_maturity_subtotal": mat_payload if mat_ok_cnt > 0 else None,
        "pending_maturity_row_count": mat_pending_cnt,
        "conflict_maturity_row_count": mat_conflict_cnt,
        "suppliers": suppliers,
        "alerts": alerts,
        "disclosures": disclosures,
    }


def compute_inventory_capital(
    session: Session,
    tenant_id: str,
    as_of_date: date | str,
    *,
    role: str = "finance",
) -> dict[str, Any]:
    """严格基于 0038 book_value_cents 核算库存占资（三态分列，不回退档案价，不重计死货）。"""
    _require_finance_role(role)
    as_of = _parse_as_of(as_of_date)
    snap_dt = session.scalar(
        text(
            "SELECT MAX(snapshot_date) FROM std_inventory_snapshots"
            " WHERE tenant_id = :t AND snapshot_date <= :as_of"
        ),
        {"t": tenant_id, "as_of": as_of},
    )
    if snap_dt is None:
        return {
            "snapshot_date": None,
            "inventory_status": "missing",
            "inventory_total_cents": None,
            "verified_inventory_subtotal_cents": None,
            "sellable_main_value_cents": 0,
            "damaged_or_unsellable_value_cents": 0,
            "expired_in_sellable_value_cents": 0,
            "unverified_row_count": 0,
            "unverified_sku_count": 0,
            "unverified_qty_by_unit": {},
            "negative_stock_row_count": 0,
            "negative_stock_qty_by_unit": {},
            "virtual_warehouse_row_count": 0,
            "sku_rows": [],
            "disclosures": ["尚未导入仓库库存快照表，库存占资与经营资金占用保持待核"],
        }

    rows = (
        session.execute(
            text(
                """
                SELECT s.product_id,
                       p.sku,
                       p.name AS product_name,
                       p.base_category,
                       w.warehouse_id,
                       w.name AS warehouse_name,
                       w.warehouse_type,
                       w.is_sellable,
                       s.on_hand,
                       s.available,
                       s.expiry_date,
                       s.book_value_cents,
                       s.cost_source
                FROM std_inventory_snapshots s
                JOIN std_products p
                  ON p.product_id = s.product_id AND p.tenant_id = s.tenant_id
                JOIN std_warehouses w
                  ON w.warehouse_id = s.warehouse_id AND w.tenant_id = s.tenant_id
                WHERE s.tenant_id = :t
                  AND s.snapshot_date = :sd
                ORDER BY COALESCE(s.book_value_cents, 0) DESC, p.sku ASC, w.name ASC
                """
            ),
            {"t": tenant_id, "sd": snap_dt},
        )
        .mappings()
        .all()
    )

    verified_total = 0
    sellable_main = 0
    damaged_unsellable = 0
    expired_in_sellable = 0
    unverified_rows = 0
    unverified_skus: set[str] = set()
    unverified_qty_by_unit: dict[str, Decimal] = {}
    neg_rows = 0
    neg_qty_by_unit: dict[str, Decimal] = {}
    virtual_rows = 0
    sku_rows: list[dict[str, Any]] = []

    # Z-P1-01：库存过期判定严格以最新快照日为基准（不按未来截数日推演未到期库存）
    eff_expiry_ref = min(as_of, snap_dt)

    for r in rows:
        wh_type = str(r["warehouse_type"] or "main")
        if wh_type == "virtual":
            virtual_rows += 1
            continue
        oh = Decimal(str(r["on_hand"] or 0))
        sku = str(r["sku"])
        cat = str(r["base_category"] or "未分类")
        if oh == 0:
            continue
        if oh < 0:
            neg_rows += 1
            neg_qty_by_unit[cat] = neg_qty_by_unit.get(cat, Decimal(0)) + oh
            continue

        cs = str(r["cost_source"] or "")
        bv = int(r["book_value_cents"]) if r["book_value_cents"] is not None else None
        if bv is None or cs not in ("snapshot_total", "snapshot_unit", "lots_sum"):
            unverified_rows += 1
            unverified_skus.add(sku)
            unverified_qty_by_unit[cat] = unverified_qty_by_unit.get(cat, Decimal(0)) + oh
            continue

        is_sellable = bool(r["is_sellable"]) and wh_type != "damaged"
        exp_d = r["expiry_date"]
        is_expired = exp_d is not None and exp_d <= eff_expiry_ref

        verified_total += bv
        if not is_sellable:
            damaged_unsellable += bv
            quality = "damaged_or_unsellable"
        elif is_expired:
            expired_in_sellable += bv
            quality = "expired_in_sellable"
        else:
            sellable_main += bv
            quality = "sellable_main"

        sku_rows.append(
            {
                "sku": sku,
                "product_name": str(r["product_name"]),
                "category": cat,
                "warehouse_name": str(r["warehouse_name"]),
                "on_hand": str(oh),
                "expiry_date": exp_d.isoformat() if exp_d is not None else None,
                "book_value_cents": bv,
                "quality": quality,
            }
        )

    disclosures: list[str] = []
    if snap_dt < as_of:
        disclosures.append(
            f"库存过期判定严格以最新库存快照日 {snap_dt.isoformat()} 为基准"
            f"（未按未来截数日 {as_of.isoformat()} 推演未到期批次）"
        )
    if virtual_rows > 0:
        disclosures.append(
            f"已排除 {virtual_rows} 条虚拟仓（virtual）记录，未默认计入实物资金占用"
        )
    if neg_rows > 0:
        disclosures.append(
            f"存在 {neg_rows} 条负库存异常行（已单列不抵扣库存金额），公司完整库存占资标待核"
        )
    if unverified_rows > 0:
        disclosures.append(
            f"存在 {unverified_rows} 行（{len(unverified_skus)} 个 SKU）缺少有效快照成本，"
            "严禁按档案进价或 0 补算，公司完整库存占资标待核"
        )

    if unverified_rows == 0 and neg_rows == 0:
        inv_status = "ready"
        inv_total: int | None = verified_total
    elif verified_total > 0:
        inv_status = "partial"
        inv_total = None
    else:
        inv_status = "pending"
        inv_total = None

    return {
        "snapshot_date": snap_dt.isoformat(),
        "inventory_status": inv_status,
        "inventory_total_cents": inv_total,
        "verified_inventory_subtotal_cents": (
            verified_total if verified_total > 0 or inv_status == "ready" else None
        ),
        "sellable_main_value_cents": sellable_main,
        "damaged_or_unsellable_value_cents": damaged_unsellable,
        "expired_in_sellable_value_cents": expired_in_sellable,
        "unverified_row_count": unverified_rows,
        "unverified_sku_count": len(unverified_skus),
        "unverified_qty_by_unit": {k: str(v) for k, v in sorted(unverified_qty_by_unit.items())},
        "negative_stock_row_count": neg_rows,
        "negative_stock_qty_by_unit": {k: str(v) for k, v in sorted(neg_qty_by_unit.items())},
        "virtual_warehouse_row_count": virtual_rows,
        "sku_rows": sku_rows,
        "disclosures": disclosures,
    }


def _build_ar_unit_breakdowns(
    session: Session,
    tenant_id: str,
    ar_snap_date: date | None,
    ar_snap_scope: str | None,
    as_of: date,
) -> dict[str, Any]:
    """构建店/人/渠道/经营单元四类应收穿透表（每客户同一维度最多归属一次，余入共享池）。"""
    if ar_snap_date is None or ar_snap_scope is None:
        return {"store": [], "rep": [], "channel": [], "unit": []}

    # Z-P1-02 / Z-P1-08：归属与维度绑定统一按 min(as_of, ar_snap_date) 观测，
    # 业务员限定 0029 白名单，维度按 canonical_key（兼容旧键）并含 valid_to 当日
    eff_obs = min(as_of, ar_snap_date)
    ar_scope_clause = "" if ar_snap_scope == "mixed" else "AND a.snapshot_scope = :scope"
    ar_params: dict[str, Any] = {"t": tenant_id, "sd": ar_snap_date, "eff_obs": eff_obs}
    if ar_snap_scope != "mixed":
        ar_params["scope"] = ar_snap_scope

    # 1) 查每客户快照行及客户主档（含结算主体归并 + 观测日生效唯一业务员判定）
    ar_rows = (
        session.execute(
            text(
                f"""
                WITH active_reps AS (
                    SELECT a.customer_id,
                           COUNT(DISTINCT a.rep_user_id) AS rep_cnt,
                           MIN(a.rep_user_id) AS single_rep
                    FROM std_assignments a
                    WHERE a.tenant_id = :t
                      AND a.assignment_source IN ('erp_master', 'admin_grant')
                      AND a.valid_from <= :eff_obs
                      AND (a.valid_to IS NULL OR a.valid_to >= :eff_obs)
                    GROUP BY a.customer_id
                ),
                cust_keys AS (
                    SELECT c.customer_id,
                           vc.canonical_key,
                           'cust:' || COALESCE(c.external_code, c.customer_id::text) AS legacy_key
                    FROM std_customers c
                    LEFT JOIN v_canonical_customers vc
                      ON vc.tenant_id = c.tenant_id AND vc.customer_id = c.customer_id
                    WHERE c.tenant_id = :t
                ),
                dim_channel AS (
                    SELECT ck.customer_id,
                           COUNT(DISTINCT b.node_key) AS cnt,
                           MIN(n.name) AS node_name
                    FROM cust_keys ck
                    JOIN ont_entity_dimension_bindings b
                      ON b.tenant_id = :t
                     AND b.entity_type = 'customer'
                     AND b.dim_key = 'channel'
                     AND (
                         b.entity_key = ck.canonical_key
                         OR b.entity_key = ck.legacy_key
                     )
                     AND b.valid_from <= :eff_obs
                     AND (b.valid_to IS NULL OR b.valid_to >= :eff_obs)
                    JOIN ont_dimension_nodes n
                      ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key
                    GROUP BY ck.customer_id
                ),
                dim_unit AS (
                    SELECT ck.customer_id,
                           b.dim_key,
                           COUNT(DISTINCT b.node_key) AS cnt,
                           MIN(n.name) AS node_name
                    FROM cust_keys ck
                    JOIN ont_entity_dimension_bindings b
                      ON b.tenant_id = :t
                     AND b.entity_type = 'customer'
                     AND b.dim_key IN ('business_unit', 'sales_region', 'route')
                     AND (
                         b.entity_key = ck.canonical_key
                         OR b.entity_key = ck.legacy_key
                     )
                     AND b.valid_from <= :eff_obs
                     AND (b.valid_to IS NULL OR b.valid_to >= :eff_obs)
                    JOIN ont_dimension_nodes n
                      ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key
                    GROUP BY ck.customer_id, b.dim_key
                )
                SELECT a.customer_id,
                       c.name AS customer_name,
                       c.customer_role,
                       COALESCE(c.billing_customer_id, a.customer_id) AS billing_entity_id,
                       COALESCE(e.name, c.name) AS billing_entity_name,
                       COALESCE(e.payment_term_days, c.payment_term_days) AS payment_term_days,
                       a.balance_cents,
                       a.bucket_0_30_cents,
                       a.bucket_31_60_cents,
                       a.bucket_61_90_cents,
                       a.bucket_91_plus_cents,
                       a.bucket_unknown_cents,
                       a.credit_balance_cents,
                       a.overdue_1_30_cents,
                       a.overdue_31_60_cents,
                       a.overdue_61_plus_cents,
                       a.overdue_unknown_cents,
                       a.aging_source,
                       a.overdue_source,
                       COALESCE(ar.rep_cnt, 0) AS rep_cnt,
                       ar.single_rep,
                       COALESCE(dc.cnt, 0) AS ch_cnt,
                       dc.node_name AS ch_name,
                       COALESCE(du_bu.cnt, 0) AS bu_cnt,
                       du_bu.node_name AS bu_name,
                       COALESCE(du_reg.cnt, 0) AS reg_cnt,
                       du_reg.node_name AS reg_name,
                       COALESCE(du_rt.cnt, 0) AS rt_cnt,
                       du_rt.node_name AS rt_name
                FROM std_ar_snapshots a
                JOIN std_customers c
                  ON c.customer_id = a.customer_id AND c.tenant_id = a.tenant_id
                LEFT JOIN std_customers e
                  ON e.customer_id = COALESCE(c.billing_customer_id, a.customer_id)
                 AND e.tenant_id = a.tenant_id
                LEFT JOIN active_reps ar ON ar.customer_id = a.customer_id
                LEFT JOIN dim_channel dc
                  ON dc.customer_id = a.customer_id
                LEFT JOIN dim_unit du_bu
                  ON du_bu.customer_id = a.customer_id
                 AND du_bu.dim_key = 'business_unit'
                LEFT JOIN dim_unit du_reg
                  ON du_reg.customer_id = a.customer_id
                 AND du_reg.dim_key = 'sales_region'
                LEFT JOIN dim_unit du_rt
                  ON du_rt.customer_id = a.customer_id
                 AND du_rt.dim_key = 'route'
                WHERE a.tenant_id = :t
                  AND a.snapshot_date = :sd
                  {ar_scope_clause}
                """
            ),
            ar_params,
        )
        .mappings()
        .all()
    )

    def _new_bucket(unit_key: str, unit_name: str, is_pool: bool = False) -> dict[str, Any]:
        return {
            "unit_key": unit_key,
            "unit_name": unit_name,
            "is_shared_pool": is_pool,
            "customer_count": 0,
            "ar_net_balance_cents": 0,
            "bucket_0_30_cents": 0,
            "bucket_31_60_cents": 0,
            "bucket_61_90_cents": 0,
            "bucket_91_plus_cents": 0,
            "bucket_unknown_cents": 0,
            "credit_balance_cents": 0,
            "overdue_total_cents": 0,
            "aging_complete": True,
            "overdue_complete": True,
            "reps": set(),
            "payment_term_days": None,
        }

    def _accum(slot: dict[str, Any], r: Any) -> None:
        slot["customer_count"] += 1
        slot["ar_net_balance_cents"] += int(r["balance_cents"] or 0)
        aging_cols = (
            r["bucket_0_30_cents"],
            r["bucket_31_60_cents"],
            r["bucket_61_90_cents"],
            r["bucket_91_plus_cents"],
            r["bucket_unknown_cents"],
            r["credit_balance_cents"],
        )
        if str(r["aging_source"] or "missing") == "erp_native" and all(
            v is not None for v in aging_cols
        ):
            slot["bucket_0_30_cents"] += int(aging_cols[0])
            slot["bucket_31_60_cents"] += int(aging_cols[1])
            slot["bucket_61_90_cents"] += int(aging_cols[2])
            slot["bucket_91_plus_cents"] += int(aging_cols[3])
            slot["bucket_unknown_cents"] += int(aging_cols[4])
            slot["credit_balance_cents"] += int(aging_cols[5])
        else:
            slot["aging_complete"] = False
        ov_cols = (
            r["overdue_1_30_cents"],
            r["overdue_31_60_cents"],
            r["overdue_61_plus_cents"],
            r["overdue_unknown_cents"],
        )
        if str(r["overdue_source"] or "missing") in ("erp_native", "term_derived") and all(
            v is not None for v in ov_cols
        ):
            slot["overdue_total_cents"] += (
                int(ov_cols[0]) + int(ov_cols[1]) + int(ov_cols[2])
            )
        else:
            slot["overdue_complete"] = False
        if int(r["rep_cnt"] or 0) == 1 and r["single_rep"]:
            slot["reps"].add(str(r["single_rep"]))
        elif int(r["rep_cnt"] or 0) > 1:
            slot["reps"].add("多人共享")
        if slot["payment_term_days"] is None and r["payment_term_days"] is not None:
            slot["payment_term_days"] = int(r["payment_term_days"])

    store_map: dict[str, dict[str, Any]] = {}
    rep_map: dict[str, dict[str, Any]] = {}
    ch_map: dict[str, dict[str, Any]] = {}
    unit_map: dict[str, dict[str, Any]] = {}

    for r in ar_rows:
        # 1) 按店（结算主体归并）
        b_id = f"cust:{int(r['billing_entity_id'])}"
        b_name = str(r["billing_entity_name"])
        if b_id not in store_map:
            store_map[b_id] = _new_bucket(b_id, b_name)
        _accum(store_map[b_id], r)

        # 2) 按人（仅唯一在效业务员直归，多人/无归属入共享池）
        rcnt = int(r["rep_cnt"] or 0)
        if rcnt == 1 and r["single_rep"]:
            rk = f"rep:{r['single_rep']}"
            rn = str(r["single_rep"])
            r_pool = False
        elif rcnt > 1:
            rk = "__pool__:multi_rep"
            rn = "多人共享门店池（不重复计数）"
            r_pool = True
        else:
            rk = "__pool__:unassigned_rep"
            rn = "未归属业务员池"
            r_pool = True
        if rk not in rep_map:
            rep_map[rk] = _new_bucket(rk, rn, is_pool=r_pool)
        _accum(rep_map[rk], r)

        # 3) 按渠道（本体唯一渠道绑定优先，否则归入角色/未归属池）
        if int(r["ch_cnt"] or 0) == 1 and r["ch_name"]:
            ck = f"ch:{r['ch_name']}"
            cn = str(r["ch_name"])
            c_pool = False
        else:
            role_label = {
                "terminal": "未绑渠道·终端门店池",
                "chain_hq": "未绑渠道·连锁总部池",
                "sub_distributor": "未绑渠道·二批商池",
                "walk_in_pool": "未绑渠道·散客池",
            }.get(str(r["customer_role"] or ""), "未归属渠道池")
            ck = f"__pool__:ch_{r['customer_role'] or 'unknown'}"
            cn = role_label
            c_pool = True
        if ck not in ch_map:
            ch_map[ck] = _new_bucket(ck, cn, is_pool=c_pool)
        _accum(ch_map[ck], r)

        # 4) 按经营单元（business_unit > sales_region > route 唯一绑定优先，余入共享池）
        if int(r["bu_cnt"] or 0) == 1 and r["bu_name"]:
            uk, un, u_pool = f"unit:bu:{r['bu_name']}", str(r["bu_name"]), False
        elif int(r["reg_cnt"] or 0) == 1 and r["reg_name"]:
            uk, un, u_pool = f"unit:reg:{r['reg_name']}", str(r["reg_name"]), False
        elif int(r["rt_cnt"] or 0) == 1 and r["rt_name"]:
            uk, un, u_pool = f"unit:rt:{r['rt_name']}", str(r["rt_name"]), False
        else:
            uk, un, u_pool = "__pool__:unassigned_unit", "未归属经营单元池", True
        if uk not in unit_map:
            unit_map[uk] = _new_bucket(uk, un, is_pool=u_pool)
        _accum(unit_map[uk], r)

    def _finalize(mp: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for s in mp.values():
            reps_sorted = sorted(s["reps"])
            out.append(
                {
                    "unit_key": s["unit_key"],
                    "unit_name": s["unit_name"],
                    "is_shared_pool": s["is_shared_pool"],
                    "customer_count": s["customer_count"],
                    "ar_net_balance_cents": s["ar_net_balance_cents"],
                    "bucket_0_30_cents": s["bucket_0_30_cents"] if s["aging_complete"] else None,
                    "bucket_31_60_cents": s["bucket_31_60_cents"] if s["aging_complete"] else None,
                    "bucket_61_90_cents": s["bucket_61_90_cents"] if s["aging_complete"] else None,
                    "bucket_91_plus_cents": (
                        s["bucket_91_plus_cents"] if s["aging_complete"] else None
                    ),
                    "bucket_unknown_cents": (
                        s["bucket_unknown_cents"] if s["aging_complete"] else None
                    ),
                    "credit_balance_cents": (
                        s["credit_balance_cents"] if s["aging_complete"] else None
                    ),
                    "overdue_total_cents": (
                        s["overdue_total_cents"] if s["overdue_complete"] else None
                    ),
                    "aging_complete": s["aging_complete"],
                    "overdue_complete": s["overdue_complete"],
                    "owner_label": "、".join(reps_sorted) if reps_sorted else "未归属",
                    "payment_term_days": s["payment_term_days"],
                }
            )
        # 正常经营单元按应收降序排在前，共享池沉底展示
        out.sort(
            key=lambda x: (
                1 if x["is_shared_pool"] else 0,
                -x["ar_net_balance_cents"],
                x["unit_key"],
            )
        )
        return out

    return {
        "store": _finalize(store_map),
        "rep": _finalize(rep_map),
        "channel": _finalize(ch_map),
        "unit": _finalize(unit_map),
    }


def query_working_capital_report(
    session: Session,
    tenant_id: str,
    as_of_date: date | str,
    *,
    role: str = "finance",
    unit_dim: str = "store",
) -> dict[str, Any]:
    """统一出口：应收账龄、应付到期、库存占资、净经营资金占用与四分量守恒穿透报告。"""
    _require_finance_role(role)
    dim = unit_dim if unit_dim in _VALID_UNIT_DIMS else "store"
    as_of = _parse_as_of(as_of_date)

    ar = compute_ar_aging(session, tenant_id, as_of, role=role)
    ap = compute_ap_maturity(session, tenant_id, as_of, role=role)
    inv = compute_inventory_capital(session, tenant_id, as_of, role=role)

    ar_sd = date.fromisoformat(ar["snapshot_date"]) if ar["snapshot_date"] else None
    ar_units = _build_ar_unit_breakdowns(session, tenant_id, ar_sd, ar["snapshot_scope"], as_of)

    # 公司级经营资金占用（含预付完整口径）
    inv_total = inv["inventory_total_cents"]
    inv_sub = inv["verified_inventory_subtotal_cents"]
    ar_net = ar["ar_net_balance_cents"]
    ap_net = ap["ap_net_balance_cents"]
    pay_tot = ap["payable_total_cents"]
    pre_tot = ap["prepayment_total_cents"]

    wc_disclosures: list[str] = [
        *inv["disclosures"],
        *ar["disclosures"],
        *ap["disclosures"],
    ]

    if (
        inv_total is not None
        and ar["balance_status"] == "ready"
        and ap["balance_status"] == "ready"
        and ap["gross_status"] == "ready"
        and ar_net is not None
        and pay_tot is not None
        and pre_tot is not None
    ):
        wc_cents: int | None = inv_total + ar_net + pre_tot - pay_tot
        wc_status = "ready"
        wc_basis = "full_four_component"
    elif (
        inv_total is not None
        and ar["balance_status"] == "ready"
        and ap["balance_status"] == "ready"
        and ar_net is not None
        and ap_net is not None
    ):
        wc_cents = inv_total + ar_net - ap_net
        wc_status = "ready_net_ap_only"
        wc_basis = "net_ap_only"
        wc_disclosures.append(
            "当前经营资金占用按「库存 + 应收 - 往来净应付」口径计算，供应商应付/预付毛额仍待核"
        )
    else:
        wc_cents = None
        wc_status = "pending_verification"
        wc_basis = "incomplete"

    known_inv_plus_ar = (
        (inv_sub + ar_net) if (inv_sub is not None and ar_net is not None) else None
    )

    # 汇总 Q1 顶部预警条（高危 91+ 天应收 + 已逾期应付 + 0-7 天集中到期应付）
    top_alerts: list[dict[str, Any]] = []
    for st in ar_units["store"]:
        b91 = st["bucket_91_plus_cents"]
        ov_t = st["overdue_total_cents"]
        if b91 is not None and b91 > 0:
            top_alerts.append(
                {
                    "severity": "critical",
                    "code": "ar_91_plus",
                    "unit_name": st["unit_name"],
                    "owner_label": st["owner_label"],
                    "amount_cents": b91,
                    "title": f"客户 {st['unit_name']} 存在 91 天以上高危应收",
                    "action_hint": f"责任人：{st['owner_label']}；核实催收与停供评估",
                }
            )
        elif ov_t is not None and ov_t > 0:
            top_alerts.append(
                {
                    "severity": "high",
                    "code": "ar_overdue",
                    "unit_name": st["unit_name"],
                    "owner_label": st["owner_label"],
                    "amount_cents": ov_t,
                    "title": f"客户 {st['unit_name']} 存在合同逾期应收",
                    "action_hint": f"责任人：{st['owner_label']}；优先跟进回款计划",
                }
            )
    top_alerts.extend(ap["alerts"])
    sev_order = {"critical": 0, "high": 1, "warn": 2}
    top_alerts.sort(key=lambda x: (sev_order.get(x["severity"], 9), -(x["amount_cents"] or 0)))

    # 四分量独立总分守恒核验（0 分误差；缺失或待核分量严禁假绿，Z-P2-02）
    inv_sku_sum = sum(int(x["book_value_cents"]) for x in inv["sku_rows"])
    inv_quality_sum = (
        int(inv["sellable_main_value_cents"])
        + int(inv["damaged_or_unsellable_value_cents"])
        + int(inv["expired_in_sellable_value_cents"])
    )
    ap_net_sum = sum(int(x["ap_net_balance_cents"]) for x in ap["suppliers"])
    ap_pay_sum = sum(
        int(x["payable_cents"]) for x in ap["suppliers"] if x["payable_cents"] is not None
    )
    ap_pre_sum = sum(
        int(x["prepayment_cents"]) for x in ap["suppliers"] if x["prepayment_cents"] is not None
    )
    ar_ready = ar["balance_status"] == "ready" and ar_net is not None
    ap_ready = ap["balance_status"] == "ready" and ap_net is not None
    ap_gross_ready = (
        ap_ready
        and ap["gross_status"] == "ready"
        and pay_tot is not None
        and pre_tot is not None
    )
    inv_ready = inv["inventory_status"] == "ready" and inv_total is not None
    conservation = {
        "inventory_ok": (
            inv_ready and inv_sku_sum == inv_total and inv_quality_sum == inv_total
        ),
        "ar_store_ok": (
            ar_ready
            and sum(x["ar_net_balance_cents"] for x in ar_units["store"]) == ar_net
        ),
        "ar_rep_ok": (
            ar_ready
            and sum(x["ar_net_balance_cents"] for x in ar_units["rep"]) == ar_net
        ),
        "ar_channel_ok": (
            ar_ready
            and sum(x["ar_net_balance_cents"] for x in ar_units["channel"]) == ar_net
        ),
        "ar_unit_ok": (
            ar_ready
            and sum(x["ar_net_balance_cents"] for x in ar_units["unit"]) == ar_net
        ),
        "ap_net_ok": ap_ready and ap_net_sum == ap_net,
        "ap_payable_ok": ap_gross_ready and ap_pay_sum == pay_tot,
        "ap_prepayment_ok": ap_gross_ready and ap_pre_sum == pre_tot,
    }
    conservation["all_ok"] = all(conservation.values())

    return {
        "as_of_date": as_of.isoformat(),
        "active_unit_dim": dim,
        "working_capital": {
            "status": wc_status,
            "basis": wc_basis,
            "working_capital_cents": wc_cents,
            "inventory_total_cents": inv_total,
            "verified_inventory_subtotal_cents": inv_sub,
            "ar_net_balance_cents": ar_net,
            "payable_total_cents": pay_tot,
            "prepayment_total_cents": pre_tot,
            "ap_net_balance_cents": ap_net,
            "known_inv_plus_ar_subtotal_cents": known_inv_plus_ar,
            "formula_label": "库存账面价值 + 应收净额 + 预付厂家款 - 应付账款",
        },
        "ar_aging": ar,
        "ap_maturity": ap,
        "inventory_capital": {
            k: v for k, v in inv.items() if k != "sku_rows"
        },
        "unit_breakdowns": {
            "store": ar_units["store"],
            "rep": ar_units["rep"],
            "channel": ar_units["channel"],
            "unit": ar_units["unit"],
            "product_inventory": inv["sku_rows"],
            "product_ap_suppliers": ap["suppliers"],
        },
        "top_alerts": top_alerts[:12],
        "conservation_check": conservation,
        "disclosures": list(dict.fromkeys(wc_disclosures)),
    }
