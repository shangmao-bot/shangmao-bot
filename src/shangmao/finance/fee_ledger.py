"""净额费用台账。

五金额字段：应收 / 实收 / 确认补偿 / 实际垫付 / 已冲减成本。
毛利二 = 毛利一 + 确认补偿 − 实际垫付
（已冲减成本的返利只披露，绝不重复计入毛利二）。
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session


def upsert_fee_entry(
    session: Session,
    tenant: str,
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
) -> int:
    row = session.execute(
        text(
            "INSERT INTO fin_fee_ledger"
            " (tenant_id, period, counterparty, item_name, receivable_cents, received_cents,"
            "  confirmed_comp_cents, advanced_cents, cost_offset_cents, due_date, owner_dept,"
            "  evidence_status)"
            " VALUES (:t, :p, :cp, :it, :r, :rc, :cc, :ad, :co, :dd, :od, :es)"
            " ON CONFLICT (tenant_id, period, counterparty, item_name) DO UPDATE SET"
            "  receivable_cents = EXCLUDED.receivable_cents,"
            "  received_cents = EXCLUDED.received_cents,"
            "  confirmed_comp_cents = EXCLUDED.confirmed_comp_cents,"
            "  advanced_cents = EXCLUDED.advanced_cents,"
            "  cost_offset_cents = EXCLUDED.cost_offset_cents,"
            "  due_date = EXCLUDED.due_date, owner_dept = EXCLUDED.owner_dept,"
            "  evidence_status = EXCLUDED.evidence_status, updated_at = now()"
            " RETURNING entry_id"
        ),
        {"t": tenant, "p": period, "cp": counterparty, "it": item_name,
         "r": receivable_cents, "rc": received_cents, "cc": confirmed_comp_cents,
         "ad": advanced_cents, "co": cost_offset_cents, "dd": due_date,
         "od": owner_dept, "es": evidence_status},
    ).scalar()
    assert row is not None
    return int(row)


_SAFE_COMP_SQL = """
    CASE
      WHEN COALESCE(subsidy_already_in_book_cost, FALSE) = TRUE THEN 0
      WHEN unique_offset_target = 'purchase_cost' THEN 0
      WHEN confirmed_comp_cents > 0
           AND cost_offset_cents > 0
           AND COALESCE(unique_offset_target, '') <> 'split_by_voucher_evidence' THEN 0
      WHEN unique_offset_target = 'split_by_voucher_evidence'
           AND (voucher_no IS NULL
                OR COALESCE(voucher_amount_cents, 0) <= 0
                OR confirmed_comp_cents + cost_offset_cents > voucher_amount_cents) THEN 0
      ELSE confirmed_comp_cents
    END
"""


def safe_fee_totals(
    session: Session,
    tenant: str,
    *,
    period_start: str | None = None,
    period_end: str | None = None,
    campaign_id: str | None = None,
) -> tuple[int, int, int, int, int, int]:
    """先全期核验同凭证，再按期间或活动汇总非共享台账，供毛利二与活动复盘共用。"""
    if campaign_id is not None:
        scope = "f.campaign_id = :cid"
        params = {"t": tenant, "cid": campaign_id}
    elif period_start and period_end:
        scope = "f.period BETWEEN :pstart AND :pend"
        params = {"t": tenant, "pstart": period_start, "pend": period_end}
    else:
        raise ValueError("请指定费用期间或活动")
    comp_sql = (
        _SAFE_COMP_SQL.replace("confirmed_comp_cents", "f.confirmed_comp_cents")
        .replace("subsidy_already_in_book_cost", "f.subsidy_already_in_book_cost")
        .replace("unique_offset_target", "f.unique_offset_target")
        .replace("cost_offset_cents", "f.cost_offset_cents")
        .replace("voucher_no", "f.voucher_no")
        .replace("voucher_amount_cents", "f.voucher_amount_cents")
    )
    row = session.execute(
        text(
            f"""
            WITH voucher_audit AS (
                SELECT voucher_no,
                       COUNT(DISTINCT voucher_amount_cents) AS amt_variants,
                       BOOL_OR(voucher_amount_cents IS NULL OR voucher_amount_cents <= 0)
                         AS bad_vamt,
                       MIN(voucher_amount_cents) AS vamt,
                       COALESCE(SUM(CASE
                           WHEN unique_offset_target = 'purchase_cost' THEN cost_offset_cents
                           WHEN unique_offset_target = 'platform_or_promo_expense' THEN
                               CASE WHEN confirmed_comp_cents > 0 THEN confirmed_comp_cents
                                    WHEN advanced_cents > 0 THEN advanced_cents
                                    ELSE 0 END
                           WHEN unique_offset_target = 'split_by_voucher_evidence'
                               THEN confirmed_comp_cents + cost_offset_cents
                           ELSE 0 END), 0) AS allocated_sum,
                       COALESCE(SUM(confirmed_comp_cents), 0) AS v_comp_sum,
                       COALESCE(SUM(cost_offset_cents), 0) AS v_off_sum
                FROM fin_fee_ledger
                WHERE tenant_id = :t AND voucher_no IS NOT NULL
                GROUP BY voucher_no
            ),
            bad_vouchers AS (
                SELECT voucher_no
                FROM voucher_audit
                WHERE bad_vamt
                   OR amt_variants <> 1
                   OR allocated_sum <> vamt
                   OR (v_comp_sum > 0 AND v_comp_sum + v_off_sum > vamt)
            )
            SELECT COALESCE(SUM(
                       CASE WHEN f.voucher_no IS NOT NULL AND bv.voucher_no IS NOT NULL THEN 0
                            ELSE ({comp_sql})
                       END
                   ), 0),
                   COALESCE(SUM(f.advanced_cents), 0),
                   COALESCE(SUM(f.cost_offset_cents), 0),
                   COUNT(*) FILTER (WHERE bv.voucher_no IS NOT NULL
                                      OR ({comp_sql}) <> f.confirmed_comp_cents),
                   COUNT(*) FILTER (WHERE f.is_shared_ka_fee IS NULL),
                   COUNT(*)
            FROM fin_fee_ledger f
            LEFT JOIN bad_vouchers bv ON bv.voucher_no = f.voucher_no
            WHERE f.tenant_id = :t
              AND {scope}
              AND COALESCE(f.is_shared_ka_fee, FALSE) = FALSE
            """
        ),
        params,
    ).one()
    # 确认补偿、垫付、冲减、待核行数、共享标记缺失行数、非共享总行数
    return (int(row[0]), int(row[1]), int(row[2]), int(row[3]), int(row[4]), int(row[5]))


def gp2_components_for_period_range(
    session: Session,
    tenant: str,
    period_start_ym: str,
    period_end_ym: str,
    gross_profit_one_cents: int,
) -> tuple[int, int, int, int]:
    """跨单月/多月统一安全口径核算毛利二：(确认补偿, 实际垫付, 毛利二, 已冲减成本披露)。

    强制排除：
    1. 跨期共同 KA 费用（is_shared_ka_fee=TRUE）；
    2. 已冲减进货成本或与 cost_offset_cents 冲突的双计确认补偿；
    3. 带凭证号但同凭证全期未通过守恒/超票面核验的确认补偿。
    """
    row = safe_fee_totals(
        session, tenant, period_start=period_start_ym, period_end=period_end_ym
    )
    comp = int(row[0] or 0)
    advanced = int(row[1] or 0)
    offset = int(row[2] or 0)
    gp2 = gross_profit_one_cents + comp - advanced
    return comp, advanced, gp2, offset


def gross_profit_two_cents(
    session: Session, tenant: str, period: str, gross_profit_one_cents: int
) -> tuple[int, int]:
    """返回 (安全毛利二, 已冲减成本合计)。排除共享 KA 费与双计补贴；后者仅披露防重算。"""
    _comp, _adv, gp2, offset = gp2_components_for_period_range(
        session, tenant, period, period, gross_profit_one_cents
    )
    return gp2, offset
