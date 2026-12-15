"""WO-54 Wave 2B 合同回归测试：W3-02 ~ W3-09 财务核算、返利、目标、临期与沙盘修复。

覆盖：
- W3-02/W3-03 部分红冲带符号净额、跨期红冲冲销锁定（瀑布、ROI、三级倒挂、返利三本账、沙盘）；
- W3-04 fee entry/claim 保留 subsidy_already_in_book_cost 与 brand_key；
- W3-05 业务员个人目标接入退货覆盖与带明细 pending 退货锁定；
- W3-06 成本齐全的真实 0 净销售不再误标 missing_cost；
- W3-07 临期清库接入 0038 快照成本与 cost_source；
- W3-08 沙盘无原单退货不再回退产品主档成本；
- W3-09 partial_month 事实查询上界收敛至有效 as_of。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from shangmao.auth.viewer import ViewerContext
from shangmao.finance.inversion_wave2 import scan_three_level_inversions_db
from shangmao.finance.rebate_tier_tracker import (
    BrandRebateProtocol,
    RebateTierStep,
    evaluate_brand_rebate_tiers_db,
)
from shangmao.finance.v2_wave1 import (
    evaluate_self_funded_campaign_roi,
    upsert_v2_fee_entry,
)
from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
from shangmao.sandbox_whatif.engine import WhatIfLevers, run_historical_whatif_sandbox
from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db
from shangmao.targets.models import (
    FeeClaimUpsertRequest,
    TargetPeriodSpec,
    classify_target_period,
)
from shangmao.targets.service import (
    query_sales_my_targets,
    query_target_profit_overview,
    upsert_fee_claim,
)

pytestmark = pytest.mark.contract


def _seed_batch(s: Any, tenant: str, tag: str = "b") -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, '2026-12-31T00:00:00Z', 'wo54-w2b', :h) RETURNING batch_id"
            ),
            {"t": tenant, "h": f"wo54-w2b-{tenant}-{tag}"},
        ).scalar_one()
    )


def _seed_customer(s: Any, tenant: str, name: str = "测试店") -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role, payment_term_days)"
                " VALUES (:t, :n, 'terminal', 30) RETURNING customer_id"
            ),
            {"t": tenant, "n": name},
        ).scalar_one()
    )


def _seed_product(
    s: Any,
    tenant: str,
    sku: str,
    *,
    cost: int | None,
    tags: list[str],
    category: str = "饮品",
) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_products ("
                " tenant_id, sku, name, base_category, channel_scope, attr_tags, unit_cost_cents"
                ") VALUES (:t, :sku, :n, :cat, 'ALL', :tags, :c) RETURNING product_id"
            ),
            {
                "t": tenant,
                "sku": sku,
                "n": sku,
                "cat": category,
                "tags": tags,
                "c": cost,
            },
        ).scalar_one()
    )


def _seed_order(
    s: Any,
    tenant: str,
    bid: int,
    cid: int,
    doc_no: str,
    bdate: str,
    *,
    is_reversal: bool = False,
    original_doc_id: int | None = None,
    status: str = "confirmed",
) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_sales_orders ("
                " tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                " delivery_store_id, batch_id, order_status, is_reversal, original_doc_id,"
                " route_name"
                ") VALUES ("
                " :t, :dn, CAST(:bd AS date), CAST(:bd AS date) + time '10:00',"
                " :c, :c, :b, :st, :rev, :orig, '城东线'"
                ") RETURNING order_id"
            ),
            {
                "t": tenant,
                "dn": doc_no,
                "bd": bdate,
                "c": cid,
                "b": bid,
                "st": status,
                "rev": is_reversal,
                "orig": original_doc_id,
            },
        ).scalar_one()
    )


def _seed_order_line(
    s: Any,
    tenant: str,
    oid: int,
    pid: int,
    *,
    qty: Decimal | int,
    price_cents: int,
    cost_cents: int | None,
) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines ("
                " tenant_id, order_id, product_id, trade_unit, trade_qty,"
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift"
                ") VALUES ("
                " :t, :o, :p, '件', :q, :pr, '件', :q, :c, FALSE"
                ") RETURNING line_id"
            ),
            {
                "t": tenant,
                "o": oid,
                "p": pid,
                "q": qty,
                "pr": price_cents,
                "c": cost_cents,
            },
        ).scalar_one()
    )


def _seed_return(
    s: Any,
    tenant: str,
    bid: int,
    cid: int,
    *,
    doc_no: str,
    bdate: str,
    status: str = "confirmed",
    is_reversal: bool = False,
    original_doc_id: int | None = None,
    with_line: bool = True,
    pid: int | None = None,
    qty: Decimal | int = 1,
    price_cents: int = 1000,
    source_order_id: int | None = None,
    source_line_id: int | None = None,
) -> int:
    rid = int(
        s.execute(
            text(
                "INSERT INTO std_returns ("
                " tenant_id, doc_no, business_date, posted_at, customer_id, batch_id,"
                " return_status, is_reversal, original_doc_id"
                ") VALUES ("
                " :t, :dn, CAST(:bd AS date), CAST(:bd AS date) + time '12:00',"
                " :c, :b, :st, :rev, :orig"
                ") RETURNING return_id"
            ),
            {
                "t": tenant,
                "dn": doc_no,
                "bd": bdate,
                "c": cid,
                "b": bid,
                "st": status,
                "rev": is_reversal,
                "orig": original_doc_id,
            },
        ).scalar_one()
    )
    if with_line and pid is not None:
        s.execute(
            text(
                "INSERT INTO std_return_lines ("
                " tenant_id, return_id, source_order_id, source_line_id, product_id,"
                " trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty,"
                " is_free_gift"
                ") VALUES ("
                " :t, :r, :so, :sl, :p, '件', :q, :pr, '件', :q, FALSE"
                ")"
            ),
            {
                "t": tenant,
                "r": rid,
                "so": source_order_id,
                "sl": source_line_id,
                "p": pid,
                "q": qty,
                "pr": price_cents,
            },
        )
    return rid


def _seed_full_coverage(
    s: Any, tenant: str, bid: int, start: str, end_inclusive: str
) -> None:
    s.execute(
        text(
            "INSERT INTO sync_batch_coverage ("
            " tenant_id, batch_id, domain, business_date, status, reason"
            ") SELECT :t, :b, d.dom, gs::date, 'complete', 'wo54-w2b'"
            " FROM generate_series(CAST(:s AS date), CAST(:e AS date), interval '1 day') gs"
            " CROSS JOIN (VALUES ('returns'), ('cost'), ('sales_lines')) AS d(dom)"
        ),
        {"t": tenant, "b": bid, "s": start, "e": end_inclusive},
    )


# ---------------------------------------------------------------- W3-02/W3-03 瀑布


def test_w3_02_waterfall_partial_and_full_reversal_signed_net(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "wf")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-WF", cost=600, tags=["brand:甲"])
        _seed_full_coverage(s, t, bid, "2026-10-01", "2026-11-30")
        # 基期 10 件 @1000 成本 600 -> 收入 10000 毛利 4000
        o_base = _seed_order(s, t, bid, cid, "SO-B", "2026-10-10")
        _seed_order_line(s, t, o_base, p, qty=10, price_cents=1000, cost_cents=600)
        # 本期 3 件原单 + 1 件部分红冲 -> 净 2 件：收入 2000 毛利 800
        o_cur = _seed_order(s, t, bid, cid, "SO-C", "2026-11-10")
        _seed_order_line(s, t, o_cur, p, qty=3, price_cents=1000, cost_cents=600)
        o_rev = _seed_order(
            s, t, bid, cid, "SO-C-REV", "2026-11-12", is_reversal=True, original_doc_id=o_cur
        )
        _seed_order_line(s, t, o_rev, p, qty=1, price_cents=1000, cost_cents=600)
        # 全额红冲 5 件应自然归零，不污染本期净额
        o_full = _seed_order(s, t, bid, cid, "SO-C-FULL", "2026-11-14")
        _seed_order_line(s, t, o_full, p, qty=5, price_cents=1000, cost_cents=600)
        o_full_rev = _seed_order(
            s, t, bid, cid, "SO-C-FULL-REV", "2026-11-15", is_reversal=True, original_doc_id=o_full
        )
        _seed_order_line(s, t, o_full_rev, p, qty=5, price_cents=1000, cost_cents=600)
    with as_role(t, "fin-1", "finance") as s:
        rep = compute_gross_margin_waterfall_db(
            s, t, baseline_period="2026-10", current_period="2026-11"
        )
    assert rep.computable is True
    assert rep.current_sales_cents == 2_000
    assert rep.current_gross_margin_cents == 800
    assert rep.cross_period_reversal_count == 0


def test_w3_03_waterfall_locks_when_early_orig_reversed_in_current(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "wfx")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-WFX", cost=600, tags=["brand:乙"])
        _seed_full_coverage(s, t, bid, "2026-09-01", "2026-11-30")
        o_sep = _seed_order(s, t, bid, cid, "SO-SEP", "2026-09-10")
        _seed_order_line(s, t, o_sep, p, qty=3, price_cents=1000, cost_cents=600)
        o_base = _seed_order(s, t, bid, cid, "SO-B", "2026-10-10")
        _seed_order_line(s, t, o_base, p, qty=10, price_cents=1000, cost_cents=600)
        o_cur = _seed_order(s, t, bid, cid, "SO-C", "2026-11-10")
        _seed_order_line(s, t, o_cur, p, qty=12, price_cents=1000, cost_cents=600)
        # 早于基期的原单在本期被红冲：必须捕获并锁定
        o_rev = _seed_order(
            s, t, bid, cid, "SO-SEP-REV", "2026-11-12", is_reversal=True, original_doc_id=o_sep
        )
        _seed_order_line(s, t, o_rev, p, qty=3, price_cents=1000, cost_cents=600)
    with as_role(t, "fin-1", "finance") as s:
        rep = compute_gross_margin_waterfall_db(
            s, t, baseline_period="2026-10", current_period="2026-11"
        )
    assert rep.computable is False
    assert rep.status == "locked_cross_period_reversal"
    assert rep.cross_period_reversal_count == 1
    assert rep.cross_period_reversal_cents == 3_000


# ---------------------------------------------------------------- W3-02/W3-03 ROI


def test_w3_02_roi_partial_reversal_signed_net(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "roi")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-ROI", cost=600, tags=["brand:丙"])
        o_base = _seed_order(s, t, bid, cid, "SO-AUG", "2026-08-10")
        _seed_order_line(s, t, o_base, p, qty=10, price_cents=1000, cost_cents=600)
        o_camp = _seed_order(s, t, bid, cid, "SO-SEP", "2026-09-10")
        _seed_order_line(s, t, o_camp, p, qty=3, price_cents=1000, cost_cents=600)
        o_rev = _seed_order(
            s, t, bid, cid, "SO-SEP-REV", "2026-09-12", is_reversal=True, original_doc_id=o_camp
        )
        _seed_order_line(s, t, o_rev, p, qty=1, price_cents=1000, cost_cents=600)
        o_rev_win = _seed_order(s, t, bid, cid, "SO-OCT", "2026-10-01")
        _seed_order_line(s, t, o_rev_win, p, qty=2, price_cents=1000, cost_cents=600)
    with as_role(t, "fin-1", "finance") as s:
        upsert_v2_fee_entry(
            s,
            t,
            "2026-09",
            "丙厂",
            "活动费",
            advanced_cents=1000,
            campaign_id="C-ROI",
            unique_offset_target="platform_or_promo_expense",
        )
        rep = evaluate_self_funded_campaign_roi(
            s,
            t,
            campaign_id="C-ROI",
            campaign_period=("2026-09-01", "2026-09-30"),
            baseline_period=("2026-08-01", "2026-08-31"),
            t_plus_days=1,
            product_ids=[p],
            customer_ids=[cid],
        )
    assert rep.cross_period_reversal_count == 0
    assert rep.campaign.net_sales_cents == 2_000
    assert rep.campaign.gross_profit_cents == 800
    assert rep.health_status != "not_computable_post_review_reversal"


def test_w3_03_roi_locks_when_baseline_orig_reversed_in_review(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "roix")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-ROIX", cost=600, tags=["brand:丁"])
        o_base = _seed_order(s, t, bid, cid, "SO-AUG", "2026-08-10")
        _seed_order_line(s, t, o_base, p, qty=5, price_cents=1000, cost_cents=600)
        o_camp = _seed_order(s, t, bid, cid, "SO-SEP", "2026-09-10")
        _seed_order_line(s, t, o_camp, p, qty=4, price_cents=1000, cost_cents=600)
        o_review = _seed_order(s, t, bid, cid, "SO-OCT", "2026-10-01")
        _seed_order_line(s, t, o_review, p, qty=2, price_cents=1000, cost_cents=600)
        o_rev = _seed_order(
            s, t, bid, cid, "SO-AUG-REV", "2026-10-01", is_reversal=True, original_doc_id=o_base
        )
        _seed_order_line(s, t, o_rev, p, qty=1, price_cents=1000, cost_cents=600)
    with as_role(t, "fin-1", "finance") as s:
        upsert_v2_fee_entry(
            s,
            t,
            "2026-09",
            "丁厂",
            "活动费",
            advanced_cents=1000,
            campaign_id="C-ROIX",
            unique_offset_target="platform_or_promo_expense",
        )
        rep = evaluate_self_funded_campaign_roi(
            s,
            t,
            campaign_id="C-ROIX",
            campaign_period=("2026-09-01", "2026-09-30"),
            baseline_period=("2026-08-01", "2026-08-31"),
            t_plus_days=1,
            product_ids=[p],
            customer_ids=[cid],
        )
    assert rep.cross_period_reversal_count == 1
    assert rep.roi is None
    assert rep.health_status == "not_computable_post_review_reversal"


# ---------------------------------------------------------------- W3-02/W3-03 倒挂


def test_w3_02_inversion_partial_reversal_full_exclusion_and_over_reversed(
    seed, as_role
) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "inv")
        cid = _seed_customer(s, t)
        p_part = _seed_product(s, t, "SKU-PART", cost=600, tags=["brand:戊"])
        p_full = _seed_product(s, t, "SKU-FULL", cost=600, tags=["brand:戊"])
        p_over = _seed_product(s, t, "SKU-OVER", cost=600, tags=["brand:戊"])
        # 部分红冲：3 件 @500 成本 600 - 1 件红冲 -> 净 2 件，亏损 200 分
        o_part = _seed_order(s, t, bid, cid, "SO-P", "2026-11-05")
        _seed_order_line(s, t, o_part, p_part, qty=3, price_cents=500, cost_cents=600)
        o_part_rev = _seed_order(
            s, t, bid, cid, "SO-P-REV", "2026-11-06", is_reversal=True, original_doc_id=o_part
        )
        _seed_order_line(s, t, o_part_rev, p_part, qty=1, price_cents=500, cost_cents=600)
        # 全额红冲：净量 0 自然排除
        o_full = _seed_order(s, t, bid, cid, "SO-F", "2026-11-07")
        _seed_order_line(s, t, o_full, p_full, qty=2, price_cents=400, cost_cents=600)
        o_full_rev = _seed_order(
            s, t, bid, cid, "SO-F-REV", "2026-11-08", is_reversal=True, original_doc_id=o_full
        )
        _seed_order_line(s, t, o_full_rev, p_full, qty=2, price_cents=400, cost_cents=600)
        # 超冲 Fail-Closed：红冲 3 > 原单 2
        o_over = _seed_order(s, t, bid, cid, "SO-O", "2026-11-09")
        _seed_order_line(s, t, o_over, p_over, qty=2, price_cents=400, cost_cents=600)
        o_over_rev = _seed_order(
            s, t, bid, cid, "SO-O-REV", "2026-11-10", is_reversal=True, original_doc_id=o_over
        )
        _seed_order_line(s, t, o_over_rev, p_over, qty=3, price_cents=400, cost_cents=600)
    with as_role(t, "fin-1", "finance") as s:
        rep = scan_three_level_inversions_db(s, t, period="2026-11")
    assert rep.l1_inverted_count == 1
    assert rep.l1_total_loss_cents == 200
    assert len(rep.items) == 1
    assert rep.items[0].l1_margin_cents == -200
    assert any("超冲" in d for d in rep.disclosures)


# ---------------------------------------------------------------- W3-02/W3-03 返利


def test_w3_02_w3_03_rebate_signed_net_cutoff_and_purchase(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "reb")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-REB", cost=600, tags=["brand:A"])
        o = _seed_order(s, t, bid, cid, "SO-REB", "2026-11-10")
        _seed_order_line(s, t, o, p, qty=10, price_cents=1000, cost_cents=600)
        o_rev = _seed_order(
            s, t, bid, cid, "SO-REB-REV", "2026-11-15", is_reversal=True, original_doc_id=o
        )
        _seed_order_line(s, t, o_rev, p, qty=2, price_cents=1000, cost_cents=600)
        # 截止日之后红冲：as_of=11-20 时不追溯
        o_future_rev = _seed_order(
            s, t, bid, cid, "SO-REB-FUT", "2026-11-25", is_reversal=True, original_doc_id=o
        )
        _seed_order_line(s, t, o_future_rev, p, qty=1, price_cents=1000, cost_cents=600)
        po = int(
            s.execute(
                text(
                    "INSERT INTO std_purchase_orders ("
                    " tenant_id, doc_no, business_date, posted_at, supplier_name,"
                    " po_status, batch_id"
                    ") VALUES (:t, 'PO-REB', '2026-11-10', '2026-11-10 09:00', 'A厂',"
                    " 'confirmed', :b) RETURNING po_id"
                ),
                {"t": t, "b": bid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_purchase_order_lines ("
                " tenant_id, po_id, product_id, trade_unit, trade_qty,"
                " trade_unit_price_cents, base_unit, base_qty"
                ") VALUES (:t, :po, :p, '件', 10, 1000, '件', 10)"
            ),
            {"t": t, "po": po, "p": p},
        )
        po_rev = int(
            s.execute(
                text(
                    "INSERT INTO std_purchase_orders ("
                    " tenant_id, doc_no, business_date, posted_at, supplier_name,"
                    " po_status, is_reversal, original_doc_id, batch_id"
                    ") VALUES (:t, 'PO-REB-REV', '2026-11-12', '2026-11-12 09:00', 'A厂',"
                    " 'confirmed', TRUE, :orig, :b) RETURNING po_id"
                ),
                {"t": t, "orig": po, "b": bid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_purchase_order_lines ("
                " tenant_id, po_id, product_id, trade_unit, trade_qty,"
                " trade_unit_price_cents, base_unit, base_qty"
                ") VALUES (:t, :po, :p, '件', 3, 1000, '件', 3)"
            ),
            {"t": t, "po": po_rev, "p": p},
        )
    sales_proto = BrandRebateProtocol(
        brand="A",
        period="2026-11",
        written_protocol_ref="REF-S",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        protocol_basis="erp_net_sales",
        tiers=(RebateTierStep(10_000, Decimal("0.05")),),
    )
    purchase_proto = BrandRebateProtocol(
        brand="A",
        period="2026-11",
        written_protocol_ref="REF-P",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        protocol_basis="erp_net_purchase",
        tiers=(RebateTierStep(10_000, Decimal("0.05")),),
    )
    with as_role(t, "fin-1", "finance") as s:
        results = evaluate_brand_rebate_tiers_db(
            s,
            t,
            protocols=[sales_proto, purchase_proto],
            as_of_date=date(2026, 11, 20),
        )
        by_basis = {r.protocol_basis: r for r in results}
        assert by_basis["erp_net_sales"].achieved_cents == 8_000
        assert by_basis["erp_net_purchase"].achieved_cents == 7_000
        late = evaluate_brand_rebate_tiers_db(
            s, t, protocols=[sales_proto], as_of_date=date(2026, 11, 30)
        )[0]
        assert late.achieved_cents == 7_000


def test_w3_03_rebate_cross_period_reversal_after_window_before_cutoff(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "rebx")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-REBX", cost=600, tags=["brand:B"])
        o = _seed_order(s, t, bid, cid, "SO-OCT", "2026-10-10")
        _seed_order_line(s, t, o, p, qty=10, price_cents=1000, cost_cents=600)
        o_rev = _seed_order(
            s, t, bid, cid, "SO-OCT-REV", "2026-11-05", is_reversal=True, original_doc_id=o
        )
        _seed_order_line(s, t, o_rev, p, qty=2, price_cents=1000, cost_cents=600)
    proto = BrandRebateProtocol(
        brand="B",
        period="2026-10",
        written_protocol_ref="REF-X",
        valid_from=date(2026, 10, 1),
        valid_to=date(2026, 10, 31),
        protocol_basis="erp_net_sales",
        tiers=(RebateTierStep(10_000, Decimal("0.05")),),
    )
    with as_role(t, "fin-1", "finance") as s:
        rep = evaluate_brand_rebate_tiers_db(
            s, t, protocols=[proto], as_of_date=date(2026, 11, 15)
        )[0]
    assert rep.achieved_cents == 8_000
    assert any("带符号净额聚合" in d for d in rep.disclosures)


# ---------------------------------------------------------------- W3-02/W3-08 沙盘


def test_w3_02_sandbox_partial_reversal_signed_net(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "sb")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-SB", cost=600, tags=["brand:己"])
        o = _seed_order(s, t, bid, cid, "SO-SB", "2026-11-10")
        _seed_order_line(s, t, o, p, qty=3, price_cents=1000, cost_cents=600)
        o_rev = _seed_order(
            s, t, bid, cid, "SO-SB-REV", "2026-11-12", is_reversal=True, original_doc_id=o
        )
        _seed_order_line(s, t, o_rev, p, qty=1, price_cents=1000, cost_cents=600)
    with as_role(t, "fin-1", "finance") as s:
        rep = run_historical_whatif_sandbox(s, t, period="2026-11", levers=WhatIfLevers())
    assert rep.computable is True
    assert rep.baseline_sales_cents == 2_000
    assert rep.baseline_cost_cents == 1_200
    assert rep.baseline_gross_margin_cents == 800


def test_w3_08_sandbox_return_without_source_line_locks_missing_cost(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "sbret")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-SBRET", cost=600, tags=["brand:庚"])
        o = _seed_order(s, t, bid, cid, "SO-SBRET", "2026-11-10")
        _seed_order_line(s, t, o, p, qty=3, price_cents=1000, cost_cents=600)
        # 非舟谱无原单退货行：严禁回退当前产品主档成本，必须进缺成本锁
        _seed_return(
            s,
            t,
            bid,
            cid,
            doc_no="RT-NO-SRC",
            bdate="2026-11-12",
            pid=p,
            qty=1,
            price_cents=1000,
            source_order_id=None,
            source_line_id=None,
        )
    with as_role(t, "fin-1", "finance") as s:
        rep = run_historical_whatif_sandbox(s, t, period="2026-11", levers=WhatIfLevers())
    assert rep.computable is False
    assert rep.status == "locked_missing_cost"
    assert rep.missing_cost_line_count >= 1


# ---------------------------------------------------------------- W3-04 fee 台账


def test_w3_04_fee_claim_preserves_brand_key_and_subsidy_flag(seed, as_role) -> None:
    t = seed.tenant_id
    viewer = ViewerContext(t, "fin-1", "finance", False)
    with as_role(t, "fin-1", "finance") as s:
        first = upsert_fee_claim(
            s,
            viewer,
            FeeClaimUpsertRequest(
                period="2026-11",
                counterparty="厂家A",
                item_name="净价返利",
                brand_key="tag:甲",
                receivable_cents=5000,
                subsidy_already_in_book_cost=True,
            ),
        )
        assert first["brand_key"] == "tag:甲"
        second = upsert_fee_claim(
            s,
            viewer,
            FeeClaimUpsertRequest(
                period="2026-11",
                counterparty="厂家A",
                item_name="净价返利",
                claimed_cents=1234,
            ),
        )
        assert second["brand_key"] == "tag:甲"
        row = s.execute(
            text(
                "SELECT brand_key, subsidy_already_in_book_cost, claimed_cents"
                " FROM fin_fee_ledger WHERE tenant_id=:t AND entry_id=:e"
            ),
            {"t": t, "e": first["entry_id"]},
        ).one()
        assert row == ("tag:甲", True, 1234)
        with pytest.raises(ValueError, match="subsidy_already_in_book_cost"):
            upsert_fee_claim(
                s,
                viewer,
                FeeClaimUpsertRequest(
                    period="2026-11",
                    counterparty="厂家A",
                    item_name="净价返利",
                    confirmed_comp_cents=100,
                ),
            )
        # preserve_extensions=True 直接写入亦不覆盖已有 TRUE 标记
        upsert_v2_fee_entry(
            s,
            t,
            "2026-11",
            "厂家A",
            "净价返利",
            preserve_extensions=True,
        )
        flag = s.execute(
            text(
                "SELECT subsidy_already_in_book_cost FROM fin_fee_ledger"
                " WHERE tenant_id=:t AND entry_id=:e"
            ),
            {"t": t, "e": first["entry_id"]},
        ).scalar()
        assert bool(flag) is True


# ---------------------------------------------------------------- W3-05 业务员目标


def _seed_rep_target_world(s: Any, tenant: str, *, with_coverage: bool) -> dict[str, Any]:
    bid = _seed_batch(s, tenant, "rep")
    cid = _seed_customer(s, tenant, "业务员门店")
    p = _seed_product(s, tenant, "SKU-REP", cost=600, tags=["brand:辛"])
    s.execute(
        text(
            "INSERT INTO std_assignments ("
            " tenant_id, customer_id, rep_user_id, valid_from, valid_to,"
            " assignment_source, import_batch_id"
            ") VALUES (:t, :c, 'rep_a', DATE '2026-01-01', NULL, 'erp_master', :b)"
        ),
        {"t": tenant, "c": cid, "b": bid},
    )
    o = _seed_order(s, tenant, bid, cid, "SO-REP", "2026-11-10")
    _seed_order_line(s, tenant, o, p, qty=10, price_cents=1000, cost_cents=600)
    if with_coverage:
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage ("
                " tenant_id, batch_id, domain, business_date, status, reason"
                ") VALUES"
                " (:t, :b, 'returns', DATE '2026-11-10', 'complete', 'wo54'),"
                " (:t, :b, 'sales_lines', DATE '2026-11-10', 'complete', 'wo54')"
            ),
            {"t": tenant, "b": bid},
        )
    s.execute(
        text(
            "INSERT INTO tgt_rep_goals ("
            " tenant_id, period, rep_user_id, brand_key, version_no,"
            " net_sales_target_cents, target_dist_stores, confirmed_by"
            ") VALUES (:t, '2026-11', 'rep_a', 'tag:辛', 1, 100000, 5, 'boss')"
        ),
        {"t": tenant},
    )
    return {"bid": bid, "cid": cid, "pid": p}


def _rep_period() -> TargetPeriodSpec:
    return classify_target_period(
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-11-20",
        today_sh=date(2026, 11, 20),
    )


def test_w3_05_sales_targets_lock_on_incomplete_coverage_and_pending_detail_return(
    seed, as_role
) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        world = _seed_rep_target_world(s, t, with_coverage=False)
    period = _rep_period()
    with as_role(t, "rep_a", "sales") as s:
        rep = query_sales_my_targets(s, ViewerContext(t, "rep_a", "sales", False), period)
    row = rep.goals[0]
    assert row.actual_net_sales_cents is None
    assert row.completion_pct is None
    assert row.remaining_cents is None
    assert row.required_daily_cents is None
    assert row.pace_hint == "unavailable"

    # 补全覆盖后恢复真实完成率
    with seed.session() as s, s.begin():
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage ("
                " tenant_id, batch_id, domain, business_date, status, reason"
                ") VALUES"
                " (:t, :b, 'returns', DATE '2026-11-10', 'complete', 'wo54'),"
                " (:t, :b, 'sales_lines', DATE '2026-11-10', 'complete', 'wo54')"
            ),
            {"t": t, "b": world["bid"]},
        )
    with as_role(t, "rep_a", "sales") as s:
        ok = query_sales_my_targets(s, ViewerContext(t, "rep_a", "sales", False), period)
    assert ok.goals[0].actual_net_sales_cents == 10_000
    assert ok.goals[0].completion_pct == 10
    assert ok.goals[0].pace_hint != "unavailable"

    # 带明细 pending 退货同样锁定（不再只查单头未拆退货）
    with seed.session() as s, s.begin():
        _seed_return(
            s,
            t,
            world["bid"],
            world["cid"],
            doc_no="RT-PENDING-DETAIL",
            bdate="2026-11-12",
            status="pending",
            pid=world["pid"],
            qty=1,
            price_cents=1000,
        )
    with as_role(t, "rep_a", "sales") as s:
        locked = query_sales_my_targets(s, ViewerContext(t, "rep_a", "sales", False), period)
    assert locked.goals[0].actual_net_sales_cents is None
    assert locked.goals[0].completion_pct is None
    assert locked.goals[0].pace_hint == "unavailable"
    with as_role(t, "boss-1", "boss") as s:
        mgmt = query_target_profit_overview(
            s, ViewerContext(t, "boss-1", "boss", False), period
        )
    team_row = next(r for r in mgmt.team_goals if r.rep_user_id == "rep_a")
    assert team_row.actual_net_sales_cents is None
    assert team_row.completion_pct is None


# ---------------------------------------------------------------- W3-06 真实零净销


def test_w3_06_true_zero_net_sales_with_full_cost_not_missing(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "zero")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-ZERO", cost=600, tags=["brand:壬"])
        _seed_full_coverage(s, t, bid, "2026-09-01", "2026-09-30")
        o = _seed_order(s, t, bid, cid, "SO-Z", "2026-09-10")
        line_id = _seed_order_line(s, t, o, p, qty=2, price_cents=1000, cost_cents=600)
        _seed_return(
            s,
            t,
            bid,
            cid,
            doc_no="RT-Z",
            bdate="2026-09-12",
            pid=p,
            qty=2,
            price_cents=1000,
            source_order_id=o,
            source_line_id=line_id,
        )
    period = classify_target_period(
        period_start="2026-09-01",
        period_end="2026-10-01",
        as_of_date="2026-09-30",
        today_sh=date(2026, 10, 5),
    )
    assert period.window_type == "full_month"
    with as_role(t, "boss-1", "boss") as s:
        tp = query_target_profit_overview(
            s, ViewerContext(t, "boss-1", "boss", False), period
        )
    brand = next(b for b in tp.brands if b.brand_key == "tag:壬")
    assert brand.cost_coverage_status == "full"
    assert brand.covered_net_sales_cents == 0
    assert brand.front_gp1_cents == 0
    assert brand.front_gm_bps is None
    assert brand.missing_cost_sales_cents == 0
    assert brand.risk_code != "missing_cost"


# ---------------------------------------------------------------- W3-07 临期成本


def test_w3_07_expiry_uses_snapshot_book_value_and_blocks_conflict_cost(
    seed, as_role
) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        wh = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        p_book = _seed_product(s, t, "SKU-BOOK", cost=999, tags=["brand:癸"])
        p_conf = _seed_product(s, t, "SKU-CONF", cost=999, tags=["brand:癸"])
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots ("
                " tenant_id, snapshot_date, warehouse_id, product_id, on_hand,"
                " allocated, available, expiry_date, book_value_cents, unit_cost_cents,"
                " cost_source"
                ") VALUES"
                " (:t, '2026-11-20', :w, :p1, 10, 0, 10, '2026-12-10', 5000, 400,"
                "  'snapshot_total'),"
                " (:t, '2026-11-20', :w, :p2, 10, 0, 10, '2026-12-10', 5000, 400,"
                "  'conflict')"
            ),
            {"t": t, "w": wh, "p1": p_book, "p2": p_conf},
        )
    with as_role(t, "boss-1", "boss") as s:
        rep = evaluate_expiry_clearance(s, t, as_of_date=date(2026, 11, 30))
    by_sku = {b.sku: b for b in rep.sellable_near_expiry}
    # 无批次优先 book_value_cents / on_hand = 500，优先于快照单价 400 与主档 999
    assert by_sku["SKU-BOOK"].unit_cost_cents == 500
    assert by_sku["SKU-BOOK"].book_cost_cents == 5_000
    # conflict 快照成本一律 NULL，绝不回退主档 999
    assert by_sku["SKU-CONF"].unit_cost_cents is None
    assert by_sku["SKU-CONF"].book_cost_cents is None
    assert rep.missing_cost_batch_count == 1


def test_w3_07_expiry_lot_cost_priority_and_no_conflict_fallback(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        wh = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓2', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        p_lot = _seed_product(s, t, "SKU-LOT", cost=999, tags=["brand:子"])
        p_lot_conf = _seed_product(s, t, "SKU-LOT-CONF", cost=999, tags=["brand:子"])
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots ("
                " tenant_id, snapshot_date, warehouse_id, product_id, on_hand,"
                " allocated, available, expiry_date, book_value_cents, unit_cost_cents,"
                " cost_source, expiry_lots"
                ") VALUES"
                " (:t, '2026-11-20', :w, :p1, 6, 0, 6, '2026-12-10', 6000, 400,"
                "  'lots_sum', CAST(:lots1 AS jsonb)),"
                " (:t, '2026-11-20', :w, :p2, 6, 0, 6, '2026-12-10', 6000, 400,"
                "  'conflict', CAST(:lots2 AS jsonb))"
            ),
            {
                "t": t,
                "w": wh,
                "p1": p_lot,
                "p2": p_lot_conf,
                "lots1": '[{"on_hand": 6, "expiry_date": "2026-12-10", "unit_cost_cents": 700}]',
                "lots2": '[{"on_hand": 6, "expiry_date": "2026-12-10"}]',
            },
        )
    with as_role(t, "boss-1", "boss") as s:
        rep = evaluate_expiry_clearance(s, t, as_of_date=date(2026, 11, 30))
    by_sku = {b.sku: b for b in rep.sellable_near_expiry}
    assert by_sku["SKU-LOT"].unit_cost_cents == 700
    assert by_sku["SKU-LOT"].book_cost_cents == 4_200
    assert by_sku["SKU-LOT-CONF"].unit_cost_cents is None
    assert by_sku["SKU-LOT-CONF"].book_cost_cents is None


# ---------------------------------------------------------------- W3-09 partial_month


def test_w3_09_partial_month_excludes_future_confirmed_orders(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "pm")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-PM", cost=600, tags=["brand:丑"])
        o_now = _seed_order(s, t, bid, cid, "SO-NOW", "2026-11-10")
        _seed_order_line(s, t, o_now, p, qty=10, price_cents=1000, cost_cents=600)
        # 未来已确认单（晚于 as_of_date）绝不可倒灌当期完成率
        o_future = _seed_order(s, t, bid, cid, "SO-FUT", "2026-11-25")
        _seed_order_line(s, t, o_future, p, qty=90, price_cents=1000, cost_cents=600)
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage ("
                " tenant_id, batch_id, domain, business_date, status, reason"
                ") VALUES"
                " (:t, :b, 'returns', DATE '2026-11-10', 'complete', 'wo54'),"
                " (:t, :b, 'sales_lines', DATE '2026-11-10', 'complete', 'wo54')"
            ),
            {"t": t, "b": bid},
        )
        s.execute(
            text(
                "INSERT INTO tgt_brand_plans ("
                " tenant_id, period, brand_key, brand_display, version_no,"
                " target_basis, target_amount_cents, std_front_gm_bps, std_source,"
                " owner_name, note, confirmed_by, is_active"
                ") VALUES (:t, '2026-11', 'tag:丑', '丑', 1, 'net_sales', 100000,"
                " 4000, 'boss_confirmed', '老板', '', 'boss', TRUE)"
            ),
            {"t": t},
        )
    period = classify_target_period(
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-11-20",
        today_sh=date(2026, 11, 20),
    )
    assert period.window_type == "partial_month"
    assert period.effective_fact_end == "2026-11-21"
    with as_role(t, "boss-1", "boss") as s:
        tp = query_target_profit_overview(
            s, ViewerContext(t, "boss-1", "boss", False), period
        )
    brand = next(b for b in tp.brands if b.brand_key == "tag:丑")
    assert brand.net_sales_cents == 10_000
    assert brand.actual_basis_cents == 10_000
    assert brand.completion_pct == 10


# ---------------------------------------------------------------- 独立审计补修回归


def test_audit_waterfall_normal_return_missing_cost_never_cancels_missing_cnt(
    seed, as_role
) -> None:
    """独立审计补修：正常退货行缺成本必须计 +1 锁定，严禁因 sign=-1 把 missing_cnt 抵成 0。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "wf-ret-mc")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-WF-MC", cost=600, tags=["brand:审"])
        _seed_full_coverage(s, t, bid, "2026-10-01", "2026-11-30")
        o_base = _seed_order(s, t, bid, cid, "SO-B-MC", "2026-10-10")
        _seed_order_line(s, t, o_base, p, qty=10, price_cents=1000, cost_cents=600)
        o_cur = _seed_order(s, t, bid, cid, "SO-C-MC", "2026-11-10")
        _seed_order_line(s, t, o_cur, p, qty=10, price_cents=1000, cost_cents=600)
        # 正常退货行（is_reversal=False）且无 source_line_id（缺成本凭据）
        _seed_return(
            s,
            t,
            bid,
            cid,
            doc_no="RET-MC-1",
            bdate="2026-11-12",
            pid=p,
            qty=2,
            price_cents=1000,
            source_order_id=None,
            source_line_id=None,
        )
    with as_role(t, "fin-1", "finance") as s:
        rep = compute_gross_margin_waterfall_db(
            s, t, baseline_period="2026-10", current_period="2026-11"
        )
    assert rep.excluded_missing_cost_disclosure.current_missing_cost_line_count >= 1
    assert rep.excluded_missing_cost_disclosure.current_excluded_sales_cents >= 2_000
    assert "SKU-WF-MC" in rep.excluded_missing_cost_disclosure.missing_cost_skus


def test_audit_sandbox_locks_on_cross_period_reversal(seed, as_role) -> None:
    """独立审计补修：沙盘遇到跨期红冲必须触发 Fail-Closed 锁定，不放行失真基线。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "sb-xrev")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-SB-XR", cost=600, tags=["brand:沙"])
        o_oct = _seed_order(s, t, bid, cid, "SO-OCT-SB", "2026-10-20")
        _seed_order_line(s, t, o_oct, p, qty=5, price_cents=1000, cost_cents=600)
        o_nov = _seed_order(s, t, bid, cid, "SO-NOV-SB", "2026-11-10")
        _seed_order_line(s, t, o_nov, p, qty=10, price_cents=1000, cost_cents=600)
        o_rev = _seed_order(
            s, t, bid, cid, "SO-OCT-REV", "2026-11-15", is_reversal=True, original_doc_id=o_oct
        )
        _seed_order_line(s, t, o_rev, p, qty=5, price_cents=1000, cost_cents=600)
    with as_role(t, "fin-1", "finance") as s:
        res = run_historical_whatif_sandbox(s, t, period="2026-11", levers=WhatIfLevers())
    assert res.computable is False


def test_audit_targets_zero_net_preserves_gift_gp1_and_locks_invalid(seed, as_role) -> None:
    """独立审计补修：0 净销含赠品成本不得硬编码 front_gp1_cents=0；含非法行时须先锁。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "zn-gift")
        cid = _seed_customer(s, t)
        p_gift = _seed_product(s, t, "SKU-GIFT", cost=600, tags=["brand:赠"])
        p_bad = _seed_product(s, t, "SKU-BAD", cost=600, tags=["brand:坏"])
        _seed_full_coverage(s, t, bid, "2026-11-01", "2026-11-30")
        # 品牌「赠」：纯赠品出货（有成本 600×2=1200，净销=0，毛利一=-1200）
        o1 = _seed_order(s, t, bid, cid, "SO-G1", "2026-11-10")
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines ("
                " tenant_id, order_id, product_id, trade_unit, trade_qty,"
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift"
                ") VALUES (:t, :o, :p, '件', 2, 0, '件', 2, 600, TRUE)"
            ),
            {"t": t, "o": o1, "p": p_gift},
        )
        # 品牌「坏」：一笔正常+全额红冲（净销=0）外加一条负价非法行 -> 必须锁为 locked
        o2 = _seed_order(s, t, bid, cid, "SO-B1", "2026-11-10")
        _seed_order_line(s, t, o2, p_bad, qty=2, price_cents=1000, cost_cents=600)
        o2_rev = _seed_order(
            s, t, bid, cid, "SO-B1-REV", "2026-11-11", is_reversal=True, original_doc_id=o2
        )
        _seed_order_line(s, t, o2_rev, p_bad, qty=2, price_cents=1000, cost_cents=600)
        o2_bad = _seed_order(s, t, bid, cid, "SO-B-NEG", "2026-11-12")
        _seed_order_line(s, t, o2_bad, p_bad, qty=1, price_cents=-500, cost_cents=600)
    period = classify_target_period(
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-11-30",
        today_sh=date(2026, 12, 5),
    )
    with as_role(t, "boss-1", "boss") as s:
        tp = query_target_profit_overview(
            s, ViewerContext(t, "boss-1", "boss", False), period
        )
    by_bk = {b.brand_key: b for b in tp.brands}
    assert by_bk["tag:赠"].cost_coverage_status == "full"
    assert by_bk["tag:赠"].covered_net_sales_cents == 0
    assert by_bk["tag:赠"].front_gp1_cents == -1_200
    assert by_bk["tag:坏"].cost_coverage_status == "locked"
    assert by_bk["tag:坏"].margin_lock_reason == "zero_price_missing_or_invalid_cost"


def test_p4_p1_2_rebate_tracker_excludes_header_only_reversals(seed, as_role) -> None:
    """P1-#2：返利阶梯在销售/退货/采购三表遇到无明细单头红冲时均须完整扣减，不回退虚增。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "p4-reb-hdr")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-HDR-REB", cost=600, tags=["brand:H"])
        # 有效销售 10*1000=10000 + 被单头红冲的销售 5*1000=5000（无行明细）
        o_keep = _seed_order(s, t, bid, cid, "SO-H-KEEP", "2026-11-05")
        _seed_order_line(s, t, o_keep, p, qty=10, price_cents=1000, cost_cents=600)
        o_rev_tgt = _seed_order(s, t, bid, cid, "SO-H-GONE", "2026-11-06")
        _seed_order_line(s, t, o_rev_tgt, p, qty=5, price_cents=1000, cost_cents=600)
        _seed_order(
            s, t, bid, cid, "SO-H-HDR-REV", "2026-11-07",
            is_reversal=True, original_doc_id=o_rev_tgt,
        )
        # 有效采购 8*1000=8000 + 被单头红冲的采购 4*1000=4000（无行明细）
        po_keep = int(
            s.execute(
                text(
                    "INSERT INTO std_purchase_orders ("
                    " tenant_id, doc_no, business_date, posted_at, supplier_name,"
                    " po_status, batch_id"
                    ") VALUES (:t, 'PO-H-KEEP', '2026-11-05', '2026-11-05 09:00', 'H厂',"
                    " 'confirmed', :b) RETURNING po_id"
                ),
                {"t": t, "b": bid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_purchase_order_lines ("
                " tenant_id, po_id, product_id, trade_unit, trade_qty,"
                " trade_unit_price_cents, base_unit, base_qty"
                ") VALUES (:t, :po, :p, '件', 8, 1000, '件', 8)"
            ),
            {"t": t, "po": po_keep, "p": p},
        )
        po_gone = int(
            s.execute(
                text(
                    "INSERT INTO std_purchase_orders ("
                    " tenant_id, doc_no, business_date, posted_at, supplier_name,"
                    " po_status, batch_id"
                    ") VALUES (:t, 'PO-H-GONE', '2026-11-06', '2026-11-06 09:00', 'H厂',"
                    " 'confirmed', :b) RETURNING po_id"
                ),
                {"t": t, "b": bid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_purchase_order_lines ("
                " tenant_id, po_id, product_id, trade_unit, trade_qty,"
                " trade_unit_price_cents, base_unit, base_qty"
                ") VALUES (:t, :po, :p, '件', 4, 1000, '件', 4)"
            ),
            {"t": t, "po": po_gone, "p": p},
        )
        s.execute(
            text(
                "INSERT INTO std_purchase_orders ("
                " tenant_id, doc_no, business_date, posted_at, supplier_name,"
                " po_status, is_reversal, original_doc_id, batch_id"
                ") VALUES (:t, 'PO-H-HDR-REV', '2026-11-07', '2026-11-07 09:00', 'H厂',"
                " 'confirmed', TRUE, :orig, :b)"
            ),
            {"t": t, "orig": po_gone, "b": bid},
        )

    sales_proto = BrandRebateProtocol(
        brand="H",
        period="2026-11",
        written_protocol_ref="REF-H-S",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        protocol_basis="erp_net_sales",
        tiers=(RebateTierStep(12_000, Decimal("0.05")),),
    )
    po_proto = BrandRebateProtocol(
        brand="H",
        period="2026-11",
        written_protocol_ref="REF-H-P",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        protocol_basis="erp_net_purchase",
        tiers=(RebateTierStep(10_000, Decimal("0.05")),),
    )
    with as_role(t, "fin-1", "finance") as s:
        res_s = evaluate_brand_rebate_tiers_db(
            s, t, protocols=[sales_proto], as_of_date=date(2026, 11, 20)
        )
        res_p = evaluate_brand_rebate_tiers_db(
            s, t, protocols=[po_proto], as_of_date=date(2026, 11, 20)
        )
    assert res_s[0].achieved_cents == 10_000
    assert res_p[0].achieved_cents == 8_000


def test_p4_p1_11_uncosted_reversal_never_cancels_missing_cost_across_four_engines(
    seed, as_role
) -> None:
    """P1-#11：缺成本红冲行不得用 -1 抵消他单缺成本或被 max(0,-1) 吞零（四引擎一致锁定）。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "p4-mc-rev")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-MC-REV", cost=600, tags=["brand:M"])
        _seed_full_coverage(s, t, bid, "2026-10-01", "2026-11-30")
        # 基期正常单（供瀑布对比）
        o_base = _seed_order(s, t, bid, cid, "SO-M-BASE", "2026-10-10")
        _seed_order_line(s, t, o_base, p, qty=10, price_cents=1000, cost_cents=600)
        # 当期：1) 正常有成本单 O1 + 其缺成本红冲 R1（line_cost=NULL）
        o1 = _seed_order(s, t, bid, cid, "SO-M-1", "2026-11-10")
        _seed_order_line(s, t, o1, p, qty=10, price_cents=1000, cost_cents=600)
        r1 = _seed_order(
            s, t, bid, cid, "SO-M-1-REV", "2026-11-11", is_reversal=True, original_doc_id=o1
        )
        _seed_order_line(s, t, r1, p, qty=2, price_cents=1000, cost_cents=None)
        # 2) 另一笔无关缺成本单 O2（原逻辑 +1 + (-1) = 0 彻底绕过锁！）
        o2 = _seed_order(s, t, bid, cid, "SO-M-2", "2026-11-12")
        _seed_order_line(s, t, o2, p, qty=3, price_cents=1000, cost_cents=None)

    with as_role(t, "fin-1", "finance") as s:
        # 1) 毛利瀑布：2 行缺成本，必须锁定，严禁被抵成 0
        wf = compute_gross_margin_waterfall_db(
            s, t, baseline_period="2026-10", current_period="2026-11"
        )
        assert wf.excluded_missing_cost_disclosure.current_missing_cost_line_count == 2
        assert wf.excluded_missing_cost_disclosure.current_excluded_sales_cents == 5_000

        # 2) v2_wave1 活动 ROI 统计窗：missing_cost_lines 须为 2
        upsert_v2_fee_entry(
            s,
            t,
            "2026-11",
            "M厂",
            "活动费",
            advanced_cents=500,
            campaign_id="C-P111",
            unique_offset_target="platform_or_promo_expense",
        )
        roi = evaluate_self_funded_campaign_roi(
            s,
            t,
            campaign_id="C-P111",
            campaign_period=("2026-11-01", "2026-11-30"),
            baseline_period=("2026-10-01", "2026-10-31"),
            t_plus_days=1,
            product_ids=[p],
            customer_ids=[cid],
        )
        assert roi.campaign.missing_cost_line_count == 2

        # 3) 历史沙盘：missing_cost_line_count 须为 2 且不可推算
        sb = run_historical_whatif_sandbox(s, t, period="2026-11", levers=WhatIfLevers())
        assert sb.missing_cost_line_count == 2
        assert sb.computable is False

        # 4) 目标与利润服务：品牌 M 必须标记缺成本金额 5000 分（严禁 +3000 - 2000 或抵消归零）
        period = classify_target_period(
            period_start="2026-11-01",
            period_end="2026-12-01",
            as_of_date="2026-11-30",
            today_sh=date(2026, 12, 5),
        )
        tp = query_target_profit_overview(
            s, ViewerContext(t, "fin-1", "finance", False), period
        )
        bm = next(b for b in tp.brands if b.brand_key == "tag:M")
        assert bm.missing_cost_sales_cents == 5_000


def test_p4_p1_12_inversion_respects_period_cutoff_no_future_reversal_rewrite(
    seed, as_role
) -> None:
    """P1-#12：2026-11 倒挂扫描严禁被 2027-01 的期后红冲（明细或单头）穿越篡改。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "p4-inv-cut")
        cid = _seed_customer(s, t)
        p1 = _seed_product(s, t, "SKU-INV-C1", cost=600, tags=["brand:K"])
        p2 = _seed_product(s, t, "SKU-INV-C2", cost=600, tags=["brand:K"])
        # 2026-11 倒挂单 1（亏损 200），2027-01 发生期后明细红冲
        o1 = _seed_order(s, t, bid, cid, "SO-IC-1", "2026-11-10")
        _seed_order_line(s, t, o1, p1, qty=2, price_cents=500, cost_cents=600)
        o1_fut = _seed_order(
            s, t, bid, cid, "SO-IC-1-FUT", "2027-01-05", is_reversal=True, original_doc_id=o1
        )
        _seed_order_line(s, t, o1_fut, p1, qty=2, price_cents=500, cost_cents=600)
        # 2026-11 倒挂单 2（亏损 300），2027-01 发生期后单头红冲
        o2 = _seed_order(s, t, bid, cid, "SO-IC-2", "2026-11-12")
        _seed_order_line(s, t, o2, p2, qty=3, price_cents=500, cost_cents=600)
        _seed_order(
            s, t, bid, cid, "SO-IC-2-FUT-HDR", "2027-01-06", is_reversal=True, original_doc_id=o2
        )
    with as_role(t, "fin-1", "finance") as s:
        rep = scan_three_level_inversions_db(s, t, period="2026-11")
    assert rep.l1_inverted_count == 2
    assert rep.l1_total_loss_cents == 500
    assert len(rep.items) == 2


# ---------------------------------------------------------------- Wave 2B P2 全量反例回归


def test_p2_w2b_1_2_inversion_price_tier_no_masking_and_wrong_sku_amount_overrev(
    seed, as_role
) -> None:
    """W2B-P2-1/2：部分红冲不让盈利行掩盖同单同品倒挂行；错品红冲与单价超额红冲均按超冲锁定。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "p2-inv-tier")
        cid = _seed_customer(s, t)
        p_mix = _seed_product(s, t, "SKU-MIX", cost=600, tags=["brand:P2A"])
        p_a = _seed_product(s, t, "SKU-ORIGA", cost=600, tags=["brand:P2A"])
        p_b = _seed_product(s, t, "SKU-WRONGB", cost=600, tags=["brand:P2A"])
        p_over = _seed_product(s, t, "SKU-OVERAMT", cost=600, tags=["brand:P2A"])

        # 1) 同单同品两价位：L1 5@500（倒挂亏 500），L2 5@800（赚 1000）；部分红冲 1@800
        o_mix = _seed_order(s, t, bid, cid, "SO-MIX-1", "2026-11-05")
        _seed_order_line(s, t, o_mix, p_mix, qty=5, price_cents=500, cost_cents=600)
        _seed_order_line(s, t, o_mix, p_mix, qty=5, price_cents=800, cost_cents=600)
        r_mix = _seed_order(
            s, t, bid, cid, "SO-MIX-1-REV", "2026-11-06", is_reversal=True, original_doc_id=o_mix
        )
        _seed_order_line(s, t, r_mix, p_mix, qty=1, price_cents=800, cost_cents=600)

        # 2) 原单仅 SKU-A 3@1000，红冲行误填 SKU-B 1@1000（错品红冲）
        o_wrong = _seed_order(s, t, bid, cid, "SO-WR-1", "2026-11-07")
        _seed_order_line(s, t, o_wrong, p_a, qty=3, price_cents=1000, cost_cents=600)
        r_wrong = _seed_order(
            s, t, bid, cid, "SO-WR-1-REV", "2026-11-08", is_reversal=True, original_doc_id=o_wrong
        )
        _seed_order_line(s, t, r_wrong, p_b, qty=1, price_cents=1000, cost_cents=600)

        # 3) 原单 3@1000（成本 600），红冲 1@2000（单价超额红冲，不得误判真倒挂）
        o_oa = _seed_order(s, t, bid, cid, "SO-OA-1", "2026-11-09")
        _seed_order_line(s, t, o_oa, p_over, qty=3, price_cents=1000, cost_cents=600)
        r_oa = _seed_order(
            s, t, bid, cid, "SO-OA-1-REV", "2026-11-10", is_reversal=True, original_doc_id=o_oa
        )
        _seed_order_line(s, t, r_oa, p_over, qty=1, price_cents=2000, cost_cents=600)

    with as_role(t, "fin-1", "finance") as s:
        rep = scan_three_level_inversions_db(s, t, period="2026-11")
    # 仅 L1 5@500（亏 500）被判倒挂，盈利行未掩盖；超额红冲未制造假倒挂
    assert rep.l1_inverted_count == 1
    assert rep.l1_total_loss_cents == 500
    assert rep.items[0].sku == "SKU-MIX"
    # 错品红冲 + 单价超额红冲 均记为超冲待核
    assert rep.missing_cost_line_count == 2
    assert any("超冲" in d for d in rep.disclosures)


def test_p2_w2b_3_4_roi_empty_baseline_unlinked_rev_and_rebate_unlinked_lock(
    seed, as_role
) -> None:
    """W2B-P2-3/4：全额红冲基期计 0 单并锁空基期；ROI 与返利遇到未关联原单红冲均锁定。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "p2-roi-reb")
        cid = _seed_customer(s, t)
        p1 = _seed_product(s, t, "SKU-ROI-B0", cost=600, tags=["brand:P2B"])
        p2 = _seed_product(s, t, "SKU-ROI-UL", cost=600, tags=["brand:P2C"])

        # 场景 1：基期仅 1 单且同窗全额红冲 -> order_count=0 -> not_computable_missing_baseline
        o_b = _seed_order(s, t, bid, cid, "SO-B0-1", "2026-10-10")
        _seed_order_line(s, t, o_b, p1, qty=5, price_cents=1000, cost_cents=600)
        o_b_rev = _seed_order(
            s, t, bid, cid, "SO-B0-1-REV", "2026-10-12", is_reversal=True, original_doc_id=o_b
        )
        _seed_order_line(s, t, o_b_rev, p1, qty=5, price_cents=1000, cost_cents=600)
        o_c = _seed_order(s, t, bid, cid, "SO-C0-1", "2026-11-10")
        _seed_order_line(s, t, o_c, p1, qty=5, price_cents=1000, cost_cents=600)
        o_r = _seed_order(s, t, bid, cid, "SO-R0-1", "2026-12-02")
        _seed_order_line(s, t, o_r, p1, qty=5, price_cents=1000, cost_cents=600)

        # 场景 2：基/活/复盘期都有正常单，但活动期有一张 original_doc_id=NULL 的已确认红冲
        o_b2 = _seed_order(s, t, bid, cid, "SO-UL-B", "2026-10-10")
        _seed_order_line(s, t, o_b2, p2, qty=5, price_cents=1000, cost_cents=600)
        o_c2 = _seed_order(s, t, bid, cid, "SO-UL-C", "2026-11-10")
        _seed_order_line(s, t, o_c2, p2, qty=10, price_cents=1000, cost_cents=600)
        o_ul_rev = _seed_order(
            s, t, bid, cid, "SO-UL-REV", "2026-11-12", is_reversal=True, original_doc_id=None
        )
        _seed_order_line(s, t, o_ul_rev, p2, qty=1, price_cents=1000, cost_cents=600)
        o_r2 = _seed_order(s, t, bid, cid, "SO-UL-R", "2026-12-02")
        _seed_order_line(s, t, o_r2, p2, qty=5, price_cents=1000, cost_cents=600)

    with as_role(t, "fin-1", "finance") as s:
        upsert_v2_fee_entry(
            s, t, "2026-11", "P2B厂", "活动1", advanced_cents=500, campaign_id="C-P2-B0",
            unique_offset_target="platform_or_promo_expense",
        )
        upsert_v2_fee_entry(
            s, t, "2026-11", "P2C厂", "活动2", advanced_cents=500, campaign_id="C-P2-UL",
            unique_offset_target="platform_or_promo_expense",
        )
        roi_b0 = evaluate_self_funded_campaign_roi(
            s, t, campaign_id="C-P2-B0",
            campaign_period=("2026-11-01", "2026-11-30"),
            baseline_period=("2026-10-01", "2026-10-31"),
            t_plus_days=3, product_ids=[p1], customer_ids=[cid],
        )
        assert roi_b0.baseline.order_count == 0
        assert roi_b0.baseline.line_count == 0
        assert roi_b0.health_status == "not_computable_missing_baseline"

        roi_ul = evaluate_self_funded_campaign_roi(
            s, t, campaign_id="C-P2-UL",
            campaign_period=("2026-11-01", "2026-11-30"),
            baseline_period=("2026-10-01", "2026-10-31"),
            t_plus_days=3, product_ids=[p2], customer_ids=[cid],
        )
        assert roi_ul.health_status == "not_computable_post_review_reversal"

        reb_proto = BrandRebateProtocol(
            brand="P2C", period="2026-11", written_protocol_ref="REF-UL",
            valid_from=date(2026, 11, 1), valid_to=date(2026, 11, 30),
            protocol_basis="erp_net_sales", tiers=(RebateTierStep(8_000, Decimal("0.05")),),
        )
        reb_res = evaluate_brand_rebate_tiers_db(
            s, t, protocols=[reb_proto], as_of_date=date(2026, 11, 20)
        )
        assert reb_res[0].enabled is False
        assert reb_res[0].status == "locked_unlinked_reversal"


def test_p2_w2b_5_over_return_after_partial_sales_reversal(seed, as_role) -> None:
    """W2B-P2-5：原单 3 件、部分红冲 1 件后退货 3 件，必须识别为超退并锁定成本。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "p2-overret")
        cid = _seed_customer(s, t)
        p = _seed_product(s, t, "SKU-OR-1", cost=600, tags=["brand:P2D"])
        _seed_full_coverage(s, t, bid, "2026-10-01", "2026-11-30")
        o_base = _seed_order(s, t, bid, cid, "SO-OR-B", "2026-10-10")
        _seed_order_line(s, t, o_base, p, qty=5, price_cents=1000, cost_cents=600)
        o_cur = _seed_order(s, t, bid, cid, "SO-OR-C", "2026-11-10")
        sol_id = _seed_order_line(s, t, o_cur, p, qty=3, price_cents=1000, cost_cents=600)
        o_rev = _seed_order(
            s, t, bid, cid, "SO-OR-REV", "2026-11-11", is_reversal=True, original_doc_id=o_cur
        )
        _seed_order_line(s, t, o_rev, p, qty=1, price_cents=1000, cost_cents=600)
        _seed_return(
            s, t, bid, cid, doc_no="RT-OR-1", bdate="2026-11-12", pid=p,
            qty=3, price_cents=1000, source_order_id=o_cur, source_line_id=sol_id,
        )
    with as_role(t, "fin-1", "finance") as s:
        wf = compute_gross_margin_waterfall_db(
            s, t, baseline_period="2026-10", current_period="2026-11"
        )
    assert wf.excluded_missing_cost_disclosure.current_missing_cost_line_count >= 1


def test_p2_w2b_6_fee_claim_subsidy_clear_split_guard_and_preserve_claimed(
    seed, as_role
) -> None:
    """W2B-P2-6：显式 False 可清除净价标记；原 TRUE 遇 split 必拒；漏传 claimed 不被清空。"""
    t = seed.tenant_id
    viewer = ViewerContext(t, "fin-1", "finance", False)
    with as_role(t, "fin-1", "finance") as s:
        res1 = upsert_fee_claim(
            s, viewer, FeeClaimUpsertRequest(
                period="2026-11", counterparty="P2E厂", item_name="陈列净价费",
                receivable_cents=1000, confirmed_comp_cents=0, cost_offset_cents=0,
                unique_offset_target="purchase_cost",
                subsidy_already_in_book_cost=True,
                claimed_cents=800, claim_submitted_at="2026-11-05",
                brand_key="tag:P2E",
            ),
        )
        eid = res1["entry_id"]
        # 1) 漏传 subsidy / claimed / claim_submitted_at 时三者均保留
        upsert_fee_claim(
            s, viewer, FeeClaimUpsertRequest(
                period="2026-11", counterparty="P2E厂", item_name="陈列净价费",
                receivable_cents=1200, confirmed_comp_cents=0, cost_offset_cents=0,
                unique_offset_target="purchase_cost",
            ),
        )
        row = s.execute(
            text(
                "SELECT subsidy_already_in_book_cost, claimed_cents, claim_submitted_at"
                " FROM fin_fee_ledger WHERE entry_id = :eid"
            ),
            {"eid": eid},
        ).one()
        assert row[0] is True
        assert int(row[1]) == 800
        assert row[2] == date(2026, 11, 5)

        # 2) 原为 TRUE 且漏传 flag 时，改写为 split_by_voucher_evidence 必须被拒绝
        with pytest.raises(ValueError, match="互斥"):
            upsert_fee_claim(
                s, viewer, FeeClaimUpsertRequest(
                    period="2026-11", counterparty="P2E厂", item_name="陈列净价费",
                    receivable_cents=1200, confirmed_comp_cents=0, cost_offset_cents=500,
                    voucher_no="V-SPLIT-1", voucher_amount_cents=1000,
                    unique_offset_target="split_by_voucher_evidence",
                ),
            )

        # 3) 显式传入 subsidy_already_in_book_cost=False 可纠正清除原 TRUE
        upsert_fee_claim(
            s, viewer, FeeClaimUpsertRequest(
                period="2026-11", counterparty="P2E厂", item_name="陈列净价费",
                receivable_cents=1200, confirmed_comp_cents=500, cost_offset_cents=0,
                unique_offset_target="platform_or_promo_expense",
                subsidy_already_in_book_cost=False,
            ),
        )
        cleared = s.execute(
            text("SELECT subsidy_already_in_book_cost FROM fin_fee_ledger WHERE entry_id = :eid"),
            {"eid": eid},
        ).scalar()
        assert cleared is False


def test_p2_w2b_7_8_9_negative_net_targets_sandbox_net_cost_and_brand_scope(
    seed, as_role
) -> None:
    """W2B-P2-7/8/9：负净销全成本标 full；沙盘净成本<=0锁定且毛利率为None；跨期红冲按品牌隔离。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = _seed_batch(s, t, "p2-tgt-sb")
        cid = _seed_customer(s, t)
        p_neg = _seed_product(s, t, "SKU-NEG-NET", cost=600, tags=["brand:P2F"])
        p_sba = _seed_product(s, t, "SKU-SB-A", cost=600, tags=["brand:P2SA"])
        p_sbb = _seed_product(s, t, "SKU-SB-B", cost=600, tags=["brand:P2SB"])
        p_sbneg = _seed_product(s, t, "SKU-SB-NC", cost=600, tags=["brand:P2NC"])
        _seed_full_coverage(s, t, bid, "2026-10-01", "2026-11-30")

        # 1) W2B-P2-7：上月售 1500、本月售 1000 + 退上月 1500 -> 净销 -500 且成本齐全
        o_prev = _seed_order(s, t, bid, cid, "SO-NEG-PREV", "2026-10-20")
        sol_prev = _seed_order_line(s, t, o_prev, p_neg, qty=3, price_cents=500, cost_cents=300)
        o_cur = _seed_order(s, t, bid, cid, "SO-NEG-CUR", "2026-11-10")
        _seed_order_line(s, t, o_cur, p_neg, qty=2, price_cents=500, cost_cents=300)
        _seed_return(
            s, t, bid, cid, doc_no="RT-NEG-1", bdate="2026-11-12", pid=p_neg,
            qty=3, price_cents=500, source_order_id=o_prev, source_line_id=sol_prev,
        )

        # 2) W2B-P2-8：品牌 P2NC 售 1000（成本 600）并退上期高成本 400（成本 700）-> 净成本 -100
        o_nc_prev = _seed_order(s, t, bid, cid, "SO-NC-PREV", "2026-10-25")
        sol_nc_prev = _seed_order_line(
            s, t, o_nc_prev, p_sbneg, qty=1, price_cents=400, cost_cents=700
        )
        o_nc_cur = _seed_order(s, t, bid, cid, "SO-NC-CUR", "2026-11-10")
        _seed_order_line(s, t, o_nc_cur, p_sbneg, qty=1, price_cents=1000, cost_cents=600)
        _seed_return(
            s, t, bid, cid, doc_no="RT-NC-1", bdate="2026-11-12", pid=p_sbneg,
            qty=1, price_cents=400, source_order_id=o_nc_prev, source_line_id=sol_nc_prev,
        )

        # 3) W2B-P2-9：品牌 P2SA 干净，品牌 P2SB 有跨期红冲 -> P2SA 沙盘可算、P2SB 锁定
        o_sa = _seed_order(s, t, bid, cid, "SO-SA-1", "2026-11-10")
        _seed_order_line(s, t, o_sa, p_sba, qty=10, price_cents=1000, cost_cents=600)
        o_sb_oct = _seed_order(s, t, bid, cid, "SO-SB-OCT", "2026-10-20")
        _seed_order_line(s, t, o_sb_oct, p_sbb, qty=5, price_cents=1000, cost_cents=600)
        o_sb_nov = _seed_order(s, t, bid, cid, "SO-SB-NOV", "2026-11-10")
        _seed_order_line(s, t, o_sb_nov, p_sbb, qty=10, price_cents=1000, cost_cents=600)
        o_sb_rev = _seed_order(
            s, t, bid, cid, "SO-SB-XREV", "2026-11-15", is_reversal=True, original_doc_id=o_sb_oct
        )
        _seed_order_line(s, t, o_sb_rev, p_sbb, qty=5, price_cents=1000, cost_cents=600)

    period = classify_target_period(
        period_start="2026-11-01", period_end="2026-12-01",
        as_of_date="2026-11-30", today_sh=date(2026, 12, 5),
    )
    with as_role(t, "fin-1", "finance") as s:
        tp = query_target_profit_overview(
            s, ViewerContext(t, "fin-1", "finance", False), period
        )
        b_neg = next(b for b in tp.brands if b.brand_key == "tag:P2F")
        assert b_neg.cost_coverage_status == "full"
        assert b_neg.covered_net_sales_cents == -500
        assert b_neg.front_gm_bps is None
        assert b_neg.risk_code != "missing_cost"

        sb_nc = run_historical_whatif_sandbox(
            s, t, period="2026-11", levers=WhatIfLevers(), brand_or_category="P2NC"
        )
        assert sb_nc.computable is False
        assert sb_nc.status == "locked_empty_period"
        assert sb_nc.baseline_margin_rate is None

        sb_a = run_historical_whatif_sandbox(
            s, t, period="2026-11", levers=WhatIfLevers(), brand_or_category="P2SA"
        )
        assert sb_a.computable is True

        sb_b = run_historical_whatif_sandbox(
            s, t, period="2026-11", levers=WhatIfLevers(), brand_or_category="P2SB"
        )
        assert sb_b.computable is False
