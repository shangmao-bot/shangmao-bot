"""TP-WO-02 PG 契约与性能测试：
1) 整租户毛利一与 gross_margin_waterfall 逐分全等 + 老财务页差异桥接；
2) 0 价/赠品缺成本锁定 vs 正价 0 成本 partial + 跨期红冲锁定 + header_only 披露；
3) 共享 counterparty 标 unallocated_counterparty + 三表孤儿品牌键探测 + 前 3 月参考中位数；
4) 500 品牌 + 4 个月单次主查询性能 < 2s。
"""

from __future__ import annotations

import time
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_queries_core import CockpitFilters
from shangmao.api.cockpit_queries_l23 import query_finance
from shangmao.auth.viewer import ViewerContext
from shangmao.db.session import rls_session
from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db
from shangmao.targets.models import FinanceTargetProfitData, classify_target_period
from shangmao.targets.service import query_target_profit_overview

pytestmark = pytest.mark.contract


def _cleanup_tenant(admin_engine, tenant_id: str) -> None:
    with Session(admin_engine) as s:
        for tbl in (
            "tgt_brand_decisions",
            "tgt_rep_goals",
            "tgt_brand_plans",
            "fin_fee_ledger",
            "std_return_lines",
            "std_returns",
            "std_sales_order_lines",
            "std_sales_orders",
            "std_purchase_order_lines",
            "std_purchase_orders",
            "std_inventory_snapshots",
            "std_assignments",
            "std_warehouses",
            "std_products",
            "std_customers",
            "sync_batch_coverage",
            "sync_batches",
            "ont_entity_dimension_bindings",
            "ont_dimension_nodes",
            "ont_dimensions",
        ):
            s.execute(text(f"DELETE FROM {tbl} WHERE tenant_id = :t"), {"t": tenant_id})
        s.commit()


def _seed_batch(s: Session, t_id: str, tag: str) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, '2026-10-31T00:00:00Z', 'tp-test', :h) RETURNING batch_id"
            ),
            {"t": t_id, "h": f"tp-{t_id}-{tag}"},
        ).scalar_one()
    )


def _seed_customer(s: Session, t_id: str, name: str) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role, payment_term_days)"
                " VALUES (:t, :n, 'terminal', 30) RETURNING customer_id"
            ),
            {"t": t_id, "n": name},
        ).scalar_one()
    )


def _seed_product(
    s: Session, t_id: str, sku: str, name: str, cat: str, cost: int | None, tags: list[str]
) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_products ("
                " tenant_id, sku, name, base_category, channel_scope, attr_tags, unit_cost_cents"
                ") VALUES (:t, :sku, :n, :cat, 'ALL', :tags, :c) RETURNING product_id"
            ),
            {"t": t_id, "sku": sku, "n": name, "cat": cat, "tags": tags, "c": cost},
        ).scalar_one()
    )


def _seed_order(
    s: Session,
    t_id: str,
    bid: int,
    cid: int,
    doc_no: str,
    bdate: str,
    *,
    status: str = "confirmed",
    is_reversal: bool = False,
    original_doc_id: int | None = None,
    header_amt: int | None = None,
) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_sales_orders ("
                " tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                " delivery_store_id, batch_id, order_status, is_reversal, original_doc_id,"
                " header_order_amount_cents"
                ") VALUES ("
                " :t, :dn, CAST(:bd AS date), :pa, :c, :c, :b, :st, :rev, :orig, :hdr"
                ") RETURNING order_id"
            ),
            {
                "t": t_id,
                "dn": doc_no,
                "bd": bdate,
                "pa": f"{bdate}T10:00:00Z",
                "c": cid,
                "b": bid,
                "st": status,
                "rev": is_reversal,
                "orig": original_doc_id,
                "hdr": header_amt,
            },
        ).scalar_one()
    )


def _seed_order_line(
    s: Session,
    t_id: str,
    oid: int,
    pid: int,
    qty: int,
    price: int,
    cost: int | None,
    *,
    is_gift: bool = False,
) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines ("
                " tenant_id, order_id, product_id, trade_unit, trade_qty,"
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift"
                ") VALUES (:t, :o, :p, '件', :q, :pr, '件', :q, :c, :g) RETURNING line_id"
            ),
            {"t": t_id, "o": oid, "p": pid, "q": qty, "pr": price, "c": cost, "g": is_gift},
        ).scalar_one()
    )


def test_gp1_matches_waterfall_exactly_and_bridges_legacy_finance(admin_engine, app_engine) -> None:
    """核心对账测试：含赠品成本 + 退货原行成本回溯 + 同期间红冲，
    targets 整租户毛利一 == gross_margin_waterfall 逐分全等，并显式解释与老 finance 页差额。
    """
    t_id = "t_tp_gp1_align"
    _cleanup_tenant(admin_engine, t_id)
    try:
        with Session(admin_engine) as s:
            bid = _seed_batch(s, t_id, "gp1")
            cid = _seed_customer(s, t_id, "测试门店")
            p1 = _seed_product(s, t_id, "SKU-A", "品牌A茶饮", "茶饮料", 700, ["brand:品牌A"])
            p2 = _seed_product(s, t_id, "SKU-B", "品牌B零食", "休闲食品", 600, ["brand:品牌B"])

            # 2026-06/07/08 三个完整自然月（用于瀑布基期 + 前 3 月参考中位数 2000 bps）
            for ym, day_str in (
                ("2026-06", "2026-06-10"),
                ("2026-07", "2026-07-10"),
                ("2026-08", "2026-08-10"),
            ):
                oid = _seed_order(s, t_id, bid, cid, f"SO-{ym}", day_str)
                _seed_order_line(s, t_id, oid, p1, 10, 1000, 800)

            # 2026-09 当期：
            # 1) 正常销售：SKU-A 卖 100*1000=100_000，行成本 800（非主档 700）-> 成本 80_000
            #    同单赠品：SKU-A 送 5*0，行成本 800 -> 赠品成本 4_000
            o_sep = _seed_order(s, t_id, bid, cid, "SO-SEP-1", "2026-09-10")
            l_sep = _seed_order_line(s, t_id, o_sep, p1, 100, 1000, 800)
            _seed_order_line(s, t_id, o_sep, p1, 5, 0, 800, is_gift=True)

            # 2) 退货关联 source_line_id（回溯行成本 800 而非主档 700）：退 10*1000，成本 8_000
            ret_sep = int(
                s.execute(
                    text(
                        "INSERT INTO std_returns ("
                        " tenant_id, doc_no, business_date, posted_at, customer_id,"
                        " batch_id, return_status"
                        ") VALUES ("
                        " :t, 'RT-SEP-1', '2026-09-12', '2026-09-12T10:00:00Z', :c,"
                        " :b, 'confirmed'"
                        ") RETURNING return_id"
                    ),
                    {"t": t_id, "c": cid, "b": bid},
                ).scalar_one()
            )
            s.execute(
                text(
                    "INSERT INTO std_return_lines ("
                    " tenant_id, return_id, product_id, source_order_id, source_line_id,"
                    " trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty,"
                    " is_free_gift"
                    ") VALUES (:t, :rid, :p, :soid, :slid, '件', 10, 1000, '件', 10, FALSE)"
                ),
                {"t": t_id, "rid": ret_sep, "p": p1, "soid": o_sep, "slid": l_sep},
            )

            # 3) SKU-B 正常单 + 同期间红冲（互抵 0）+ 正常单 50*1000（仅主档有成本）-> 缺成本待核
            o_b_orig = _seed_order(s, t_id, bid, cid, "SO-B-ORIG", "2026-09-05")
            _seed_order_line(s, t_id, o_b_orig, p2, 30, 1000, 600)
            o_b_rev = _seed_order(
                s,
                t_id,
                bid,
                cid,
                "SO-B-REV",
                "2026-09-06",
                is_reversal=True,
                original_doc_id=o_b_orig,
            )
            _seed_order_line(s, t_id, o_b_rev, p2, 30, 1000, 600)
            o_b_ok = _seed_order(s, t_id, bid, cid, "SO-B-OK", "2026-09-15")
            _seed_order_line(s, t_id, o_b_ok, p2, 50, 1000, None)

            # 覆盖表放行瀑布校验
            s.execute(
                text(
                    "INSERT INTO sync_batch_coverage "
                    "(tenant_id, batch_id, domain, business_date, status, reason) "
                    "SELECT :t, :b, d.dom, gs::date, 'complete', 'tp-test' "
                    "FROM generate_series('2026-08-01'::date, '2026-09-30'::date,"
                    "     interval '1 day') AS gs "
                    "CROSS JOIN (VALUES ('returns'), ('cost'), ('sales_lines')) AS d(dom)"
                ),
                {"t": t_id, "b": bid},
            )
            for d_cov in ("2026-09-03", "2026-09-05", "2026-09-06", "2026-09-10", "2026-09-11"):
                s.execute(
                    text(
                        "INSERT INTO sync_batch_coverage("
                        " tenant_id, batch_id, domain, business_date, status, reason"
                        ") VALUES (:t, :b, 'returns', CAST(:d AS date), 'complete', 'test')"
                    ),
                    {"t": t_id, "b": bid, "d": d_cov},
                )
            s.commit()

        viewer = ViewerContext(tenant_id=t_id, user_id="u_boss", role="boss", is_demo=False)
        period = classify_target_period(
            period_start="2026-09-01",
            period_end="2026-10-01",
            as_of_date="2026-09-30",
            today_sh=date(2026, 10, 10),
        )
        with rls_session(t_id, "u_boss", "boss", engine=app_engine) as s:
            tp = query_target_profit_overview(s, viewer, period)
            assert isinstance(tp, FinanceTargetProfitData)

            wf = compute_gross_margin_waterfall_db(
                s, t_id, baseline_period="2026-08", current_period="2026-09"
            )
            # SKU-A: net_sales=90_000; net_cost=80_000+4_000-8_000=76_000; GP1=14_000
            # SKU-B 有 50_000 分销售无行成本，不能拿当前主档回填历史毛利。
            row_a = next(b for b in tp.brands if b.brand_key == "tag:品牌A")
            row_b = next(b for b in tp.brands if b.brand_key == "tag:品牌B")
            assert row_a.front_gp1_cents == 14_000
            assert row_a.gift_cost_cents == 4_000
            assert row_a.ref_90d_gm_bps == 2000
            assert row_b.front_gp1_cents is None
            assert row_b.missing_cost_sales_cents == 50_000
            assert row_b.cost_coverage_status == "missing"

            tp_total_gp1 = sum(b.front_gp1_cents or 0 for b in tp.brands)
            assert tp_total_gp1 == wf.current_gross_margin_cents == 14_000

            # 统一口径后 finance 页与瀑布/目标页毛利一同口径完全一致（14_000）
            fin_env = query_finance(
                s,
                viewer,
                CockpitFilters(
                    period_start="2026-09-01",
                    period_end="2026-10-01",
                    as_of_date="2026-09-30",
                ),
            )
            fin_gp1 = fin_env.data["kpi"]["gross_profit_one_cents"]
            assert fin_gp1 == tp_total_gp1 == 14_000
    finally:
        _cleanup_tenant(admin_engine, t_id)


def test_edge_locks_header_only_unallocated_cp_and_3table_orphans(admin_engine, app_engine) -> None:
    """实测：0 价赠品缺成本锁品牌、正价 0 成本标 partial、跨期红冲锁定、header_only 披露、
    共享 counterparty 标 unallocated_counterparty、三表孤儿品牌键全探测。
    """
    t_id = "t_tp_edges"
    _cleanup_tenant(admin_engine, t_id)
    try:
        with Session(admin_engine) as s:
            bid = _seed_batch(s, t_id, "edges")
            cid = _seed_customer(s, t_id, "边缘店")
            p_gift = _seed_product(s, t_id, "G1", "赠品缺价", "饮料", None, ["brand:缺价品牌"])
            p_part = _seed_product(s, t_id, "P1", "部分缺价", "饮料", 0, ["brand:部分品牌"])
            p_rev = _seed_product(s, t_id, "R1", "跨期红冲", "饮料", 500, ["brand:红冲品牌"])

            # 1) 缺价品牌：1 条正销 + 1 条 0 价赠品缺成本 -> 整品牌必须 locked！
            o1 = _seed_order(s, t_id, bid, cid, "E-O1", "2026-09-05")
            _seed_order_line(s, t_id, o1, p_gift, 10, 1000, 700)
            _seed_order_line(s, t_id, o1, p_gift, 2, 0, None, is_gift=True)

            # 2) 部分品牌：1 条有成本 10_000 + 1 条正价 0 成本占位 5_000 -> partial 且 missing=5_000
            o2 = _seed_order(s, t_id, bid, cid, "E-O2", "2026-09-06")
            _seed_order_line(s, t_id, o2, p_part, 10, 1000, 700)
            _seed_order_line(s, t_id, o2, p_part, 5, 1000, 0)

            # 3) 跨期红冲：原单 08-25，红冲 09-03 -> 锁定红冲品牌
            o3_orig = _seed_order(s, t_id, bid, cid, "E-O3-A", "2026-08-25")
            o3_rev = _seed_order(
                s,
                t_id,
                bid,
                cid,
                "E-O3-R",
                "2026-09-03",
                is_reversal=True,
                original_doc_id=o3_orig,
            )
            o3_norm = _seed_order(s, t_id, bid, cid, "E-O3-N", "2026-09-10")
            for oid in (o3_orig, o3_rev, o3_norm):
                _seed_order_line(s, t_id, oid, p_rev, 10, 1000, 500)

            # 4) header_only 订单 25_000 分
            _seed_order(
                s, t_id, bid, cid, "E-HDR", "2026-09-11", status="header_only", header_amt=25_000
            )

            # 5) 共享 counterparty 与三表孤儿品牌键
            s.execute(
                text(
                    "INSERT INTO tgt_brand_plans("
                    " tenant_id, period, brand_key, brand_display, version_no,"
                    " target_basis, target_amount_cents, std_front_gm_bps, std_source,"
                    " fee_counterparty, confirmed_by"
                    ") VALUES"
                    " (:t, '2026-09', 'tag:部分品牌', '部分品牌', 1,"
                    "  'net_sales', 50000, 4000, 'boss_confirmed', '共享厂家', 'u_boss'),"
                    " (:t, '2026-09', 'tag:红冲品牌', '红冲品牌', 1,"
                    "  'net_sales', 50000, 4000, 'boss_confirmed', '共享厂家', 'u_boss'),"
                    " (:t, '2026-09', 'tag:孤儿计划品牌', '孤儿计划', 1,"
                    "  'net_sales', 50000, 1000, 'boss_confirmed', NULL, 'u_boss')"
                ),
                {"t": t_id},
            )
            s.execute(
                text(
                    "INSERT INTO fin_fee_ledger("
                    " tenant_id, period, counterparty, item_name, receivable_cents, brand_key"
                    ") VALUES"
                    " (:t, '2026-09', '共享厂家', '季度返利', 30000, NULL),"
                    " (:t, '2026-09', '某厂家', '陈列费', 10000, 'tag:孤儿台账品牌')"
                ),
                {"t": t_id},
            )
            s.execute(
                text(
                    "INSERT INTO tgt_rep_goals("
                    " tenant_id, period, rep_user_id, brand_key, version_no,"
                    " net_sales_target_cents, confirmed_by"
                    ") VALUES (:t, '2026-09', 'rep_x', 'tag:孤儿个人品牌', 1, 10000, 'u_boss')"
                ),
                {"t": t_id},
            )
            for d_cov in ("2026-09-03", "2026-09-05", "2026-09-06", "2026-09-10", "2026-09-11"):
                s.execute(
                    text(
                        "INSERT INTO sync_batch_coverage("
                        " tenant_id, batch_id, domain, business_date, status, reason"
                        ") VALUES (:t, :b, 'returns', CAST(:d AS date), 'complete', 'test')"
                    ),
                    {"t": t_id, "b": bid, "d": d_cov},
                )
            s.commit()

        viewer = ViewerContext(tenant_id=t_id, user_id="u_boss", role="boss", is_demo=False)
        period = classify_target_period(
            period_start="2026-09-01",
            period_end="2026-10-01",
            as_of_date="2026-09-30",
            today_sh=date(2026, 10, 10),
        )
        with rls_session(t_id, "u_boss", "boss", engine=app_engine) as s:
            tp = query_target_profit_overview(s, viewer, period)
            assert isinstance(tp, FinanceTargetProfitData)
            assert tp.unattributed_header_only_cents == 25_000
            assert tp.target_period_status == "partial"

            by_bk = {b.brand_key: b for b in tp.brands}
            assert by_bk["tag:缺价品牌"].cost_coverage_status == "locked"
            assert by_bk["tag:缺价品牌"].margin_lock_reason == "zero_price_missing_or_invalid_cost"
            assert by_bk["tag:缺价品牌"].front_gp1_cents is None

            assert by_bk["tag:部分品牌"].cost_coverage_status == "partial"
            assert by_bk["tag:部分品牌"].missing_cost_sales_cents == 5_000
            assert by_bk["tag:部分品牌"].front_gp1_cents == 3_000
            assert by_bk["tag:部分品牌"].rebate_status == "unallocated_counterparty"
            assert by_bk["tag:部分品牌"].break_even_status == "margin_unavailable"
            assert by_bk["tag:部分品牌"].margin_gap_cents is None
            assert by_bk["tag:部分品牌"].risk_code == "missing_cost"

            assert by_bk["tag:红冲品牌"].cost_coverage_status == "locked"
            assert by_bk["tag:红冲品牌"].margin_lock_reason == "cross_period_reversal"
            assert by_bk["tag:红冲品牌"].rebate_status == "unallocated_counterparty"

            orphan_pairs = {(o.source_table, o.brand_key) for o in tp.orphaned_brand_keys}
            assert ("tgt_brand_plans", "tag:孤儿计划品牌") in orphan_pairs
            assert ("fin_fee_ledger", "tag:孤儿台账品牌") in orphan_pairs
            assert ("tgt_rep_goals", "tag:孤儿个人品牌") in orphan_pairs
    finally:
        _cleanup_tenant(admin_engine, t_id)


def test_500_brands_4_months_performance_under_2s(admin_engine, app_engine) -> None:
    """性能红线：500 品牌 + 4 个月（含前 3 个完整月 CTE）主查询耗时 < 2s。"""
    t_id = "t_tp_perf500"
    _cleanup_tenant(admin_engine, t_id)
    try:
        with Session(admin_engine) as s:
            bid = _seed_batch(s, t_id, "perf500")
            cid = _seed_customer(s, t_id, "性能店")
            s.execute(
                text(
                    "INSERT INTO std_products ("
                    " tenant_id, sku, name, base_category, channel_scope,"
                    " attr_tags, unit_cost_cents"
                    ") SELECT :t, 'PSKU-' || g, '性能品' || g, '饮料', 'ALL',"
                    "         ARRAY['brand:性能品牌' || g], 700"
                    " FROM generate_series(1, 500) AS g"
                ),
                {"t": t_id},
            )
            for idx, dstr in enumerate(("2026-06-15", "2026-07-15", "2026-08-15", "2026-09-15")):
                oid = _seed_order(s, t_id, bid, cid, f"PO-{idx}", dstr)
                s.execute(
                    text(
                        "INSERT INTO std_sales_order_lines ("
                        " tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        " trade_unit_price_cents, base_unit, base_qty,"
                        " unit_cost_cents, is_free_gift"
                        ") SELECT :t, :oid, p.product_id, '件', 10, 1000, '件', 10, 750, FALSE"
                        " FROM std_products p WHERE p.tenant_id = :t"
                    ),
                    {"t": t_id, "oid": oid},
                )
            for d_cov in ("2026-09-03", "2026-09-05", "2026-09-06", "2026-09-10", "2026-09-11"):
                s.execute(
                    text(
                        "INSERT INTO sync_batch_coverage("
                        " tenant_id, batch_id, domain, business_date, status, reason"
                        ") VALUES (:t, :b, 'returns', CAST(:d AS date), 'complete', 'test')"
                    ),
                    {"t": t_id, "b": bid, "d": d_cov},
                )
            s.commit()

        viewer = ViewerContext(tenant_id=t_id, user_id="u_boss", role="boss", is_demo=False)
        period = classify_target_period(
            period_start="2026-09-01",
            period_end="2026-10-01",
            as_of_date="2026-09-30",
            today_sh=date(2026, 10, 10),
        )
        with rls_session(t_id, "u_boss", "boss", engine=app_engine) as s:
            t0 = time.perf_counter()
            tp = query_target_profit_overview(s, viewer, period)
            elapsed = time.perf_counter() - t0
            assert isinstance(tp, FinanceTargetProfitData)
            assert len(tp.brands) == 500
            assert elapsed < 2.0, f"500 品牌查询耗时 {elapsed:.3f}s 超过 2.0s 门禁"
    finally:
        _cleanup_tenant(admin_engine, t_id)
