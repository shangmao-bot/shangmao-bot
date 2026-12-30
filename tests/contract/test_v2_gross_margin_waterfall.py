"""V2-WO-03 L1 三因子毛利瀑布契约测试（含 Opus 全部 3 P0 + 5 P1 红队回归 PoC）。"""

from __future__ import annotations

import inspect
from decimal import Decimal

import pytest
from sqlalchemy import text

from shangmao.llm.verifier import verify_text
from shangmao.security.egress import DataEgressGuard, EgressContext, EgressPolicy
from shangmao.semantic.gross_margin_waterfall import (
    MissingCostDisclosure,
    WaterfallBucketInput,
    compute_gross_margin_waterfall,
    compute_gross_margin_waterfall_db,
    render_waterfall_summary,
)


def _seed_waterfall_world(session, tenant_id: str, suffix: str = "1"):
    bid = session.execute(
        text(
            "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
            " VALUES (:t, '2026-11-30T00:00:00Z', 'exp', :h) RETURNING batch_id"
        ),
        {"t": tenant_id, "h": f"wf-{tenant_id}-{suffix}"},
    ).scalar()
    cid = session.execute(
        text(
            "INSERT INTO std_customers (tenant_id, name, customer_role, payment_term_days)"
            " VALUES (:t, :n, 'terminal', 15) RETURNING customer_id"
        ),
        {"t": tenant_id, "n": f"瀑布门店-{suffix}"},
    ).scalar()
    p_a = session.execute(
        text(
            "INSERT INTO std_products"
            " (tenant_id, sku, name, base_category, channel_scope, attr_tags, unit_cost_cents)"
            " VALUES (:t, :s, '高毛利饮品', '饮品', 'KA', ARRAY['brand:甲牌'], 600)"
            " RETURNING product_id"
        ),
        {"t": tenant_id, "s": f"SKU-A-{suffix}"},
    ).scalar()
    p_b = session.execute(
        text(
            "INSERT INTO std_products"
            " (tenant_id, sku, name, base_category, channel_scope, attr_tags, unit_cost_cents)"
            " VALUES (:t, :s, '低毛利粮油', '粮油', '流通', ARRAY['brand:乙牌'], 900)"
            " RETURNING product_id"
        ),
        {"t": tenant_id, "s": f"SKU-B-{suffix}"},
    ).scalar()
    p_missing = session.execute(
        text(
            "INSERT INTO std_products"
            " (tenant_id, sku, name, base_category, channel_scope, attr_tags, unit_cost_cents)"
            " VALUES (:t, :s, '缺成本新品', '休食', 'KA', ARRAY['brand:丙牌'], NULL)"
            " RETURNING product_id"
        ),
        {"t": tenant_id, "s": f"SKU-MISS-{suffix}"},
    ).scalar()
    assert bid
    assert cid
    assert p_a
    assert p_b
    assert p_missing
    return int(bid), int(cid), int(p_a), int(p_b), int(p_missing)


def _seed_complete_coverage(session, tenant_id: str, batch_id: int, biz_date: str) -> None:
    for dom in ("returns", "cost", "sales_lines"):
        session.execute(
            text(
                "INSERT INTO sync_batch_coverage (tenant_id, batch_id, domain,"
                " business_date, status, reason)"
                " VALUES (:t, :b, :dom, :dt, 'complete', 'test_seed')"
            ),
            {"t": tenant_id, "b": batch_id, "dom": dom, "dt": biz_date},
        )


def _seed_complete_coverage_range(
    session, tenant_id: str, batch_id: int, start_date: str, end_date: str
) -> None:
    session.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, d.dom, gs::date, 'complete', 'test_seed_range'"
            " FROM generate_series(CAST(:d1 AS date), CAST(:d2 AS date), interval '1 day') AS gs"
            " CROSS JOIN (VALUES ('returns'), ('cost'), ('sales_lines')) AS d(dom)"
        ),
        {"t": tenant_id, "b": batch_id, "d1": start_date, "d2": end_date},
    )


def _insert_order_line(
    session,
    tenant_id: str,
    batch_id: int,
    customer_id: int,
    product_id: int,
    *,
    doc_no: str,
    biz_date: str,
    qty: int,
    price_cents: int,
    route_name: str = "东区",
    line_cost_cents: int | None = None,
    is_reversal: bool = False,
    original_doc_id: int | None = None,
    order_status: str = "confirmed",
    seed_coverage: bool = True,
) -> int:
    oid = session.execute(
        text(
            "INSERT INTO std_sales_orders"
            " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
            "  delivery_store_id, is_reversal, original_doc_id, route_name,"
            "  order_status, batch_id)"
            " VALUES (:t, :d, :dt, '2026-11-20T10:00:00Z', :cid, :cid,"
            "  :rev, :orig, :rn, :st, :b)"
            " RETURNING order_id"
        ),
        {
            "t": tenant_id,
            "d": doc_no,
            "dt": biz_date,
            "cid": customer_id,
            "rev": is_reversal,
            "orig": original_doc_id,
            "rn": route_name,
            "st": order_status,
            "b": batch_id,
        },
    ).scalar()
    assert oid is not None
    session.execute(
        text(
            "INSERT INTO std_sales_order_lines"
            " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
            "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
            " VALUES (:t, :oid, :pid, '箱', :q, :pr, '箱', :q, :cost)"
        ),
        {
            "t": tenant_id,
            "oid": int(oid),
            "pid": product_id,
            "q": qty,
            "pr": price_cents,
            "cost": line_cost_cents,
        },
    )
    if seed_coverage:
        _seed_complete_coverage(session, tenant_id, batch_id, biz_date)
    return int(oid)


class TestExactThreeFactorWaterfallMathAndOpusGuards:
    """精确三因子恒等式 + Opus P0-1/P0-2/P1-2/P1-4 纯函数回归。"""

    def test_exact_identity_hand_calculated_and_with_new_bucket(self):
        rep = compute_gross_margin_waterfall(
            [
                WaterfallBucketInput("甲牌::KA", 10_000, 4_000),
                WaterfallBucketInput("乙牌::流通", 10_000, 1_000),
            ],
            [
                WaterfallBucketInput("甲牌::KA", 18_000, 6_300),
                WaterfallBucketInput("乙牌::流通", 6_000, 900),
                WaterfallBucketInput("丙牌::特渠", 6_000, 1_800),
            ],
            split_dimension="brand_x_channel",
        )
        assert rep.computable is True
        assert rep.delta_gross_margin_cents == 4_000
        assert rep.scale_effect_cents == 2_500
        assert rep.mix_effect_cents == 1_800
        assert rep.margin_rate_effect_cents == -300
        assert (
            rep.scale_effect_cents + rep.mix_effect_cents + rep.margin_rate_effect_cents
            == rep.delta_gross_margin_cents
        )

    def test_largest_remainder_exact_tieout_under_irrational_ratios(self):
        rep = compute_gross_margin_waterfall(
            [
                WaterfallBucketInput("A::KA", 701, 211),
                WaterfallBucketInput("B::流通", 1303, 197),
            ],
            [
                WaterfallBucketInput("A::KA", 1117, 389),
                WaterfallBucketInput("B::流通", 907, 131),
            ],
            split_dimension="category_x_channel",
        )
        assert rep.computable is True
        assert rep.scale_effect_cents is not None
        assert rep.mix_effect_cents is not None
        assert rep.margin_rate_effect_cents is not None
        assert (
            rep.scale_effect_cents + rep.mix_effect_cents + rep.margin_rate_effect_cents
            == rep.delta_gross_margin_cents
        )

    def test_opus_p0_1_zero_sales_nonzero_margin_and_negative_bucket_lock_not_crash(self):
        # Opus P0-1 PoC：赠品桶 sales=0, gm=-500 -> 优雅降级锁定，绝不抛 RuntimeError
        r_gift = compute_gross_margin_waterfall(
            [
                WaterfallBucketInput("A::KA", 1_000, 100),
                WaterfallBucketInput("赠品::KA", 0, -500),
            ],
            [WaterfallBucketInput("A::KA", 1_000, 100)],
        )
        assert r_gift.computable is False
        assert r_gift.status == "locked_zero_sales_nonzero_margin_bucket"

        # Opus P1-2：净负销售桶 -> 降级锁定，绝不抛 ValueError
        r_neg = compute_gross_margin_waterfall(
            [WaterfallBucketInput("A::KA", -5_000, -1_000)],
            [WaterfallBucketInput("A::KA", 10_000, 2_000)],
        )
        assert r_neg.computable is False
        assert r_neg.status == "locked_negative_sales_bucket"

    def test_opus_p0_2_per_period_missing_cost_cannot_be_diluted_by_other_period(self):
        # Opus P0-2 PoC：基期缺成本 90%（excluded=90000 vs valid=10000），本期 300万全有成本
        # 逐期校验必须锁定，绝不允许被本期大额稀释到 2.9% 而放行
        rep = compute_gross_margin_waterfall(
            [WaterfallBucketInput("A::KA", 10_000, 3_000)],
            [WaterfallBucketInput("A::KA", 3_000_000, 900_000)],
            missing_cost_disclosure=MissingCostDisclosure(
                baseline_missing_cost_line_count=30,
                baseline_excluded_sales_cents=90_000,
                missing_cost_skus=("SKU-MISS",),
            ),
            max_missing_cost_sales_ratio=Decimal("0.05"),
        )
        assert rep.computable is False
        assert rep.status == "locked_insufficient_cost_coverage"

        # Opus P1-4：负 excluded_sales_cents 企图绕过守卫 -> ValueError
        with pytest.raises(ValueError, match="非负整数分"):
            compute_gross_margin_waterfall(
                [WaterfallBucketInput("A::KA", 10_000, 3_000)],
                [WaterfallBucketInput("A::KA", 10_000, 3_000)],
                missing_cost_disclosure=MissingCostDisclosure(
                    baseline_missing_cost_line_count=10,
                    baseline_excluded_sales_cents=-100_000,
                ),
            )


class TestWaterfallDBRLSReversalsAndEgress:
    """真实 PG 三维度、退货扣减、同/跨期/未关联红冲、非 confirmed 隔离、RLS 与 Egress/Verifier。"""

    def test_db_waterfall_exact_tieout_returns_deduction_egress_and_verifier(self, seed, as_role):
        t = seed.tenant_id
        with seed.session() as admin_s:
            bid, cid, p_a, p_b, p_miss = _seed_waterfall_world(admin_s, t, "db")
            _seed_complete_coverage_range(admin_s, t, bid, "2026-10-01", "2026-11-30")
            # 基期 2026-10：A 卖10箱@1000(成本600->毛利4000)；B 卖10箱@1000(成本900->毛利1000)
            _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_a,
                line_cost_cents=600,
                doc_no="SO-B-A",
                biz_date="2026-10-10",
                qty=10,
                price_cents=1000,
                seed_coverage=False,
            )
            _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_b,
                line_cost_cents=900,
                doc_no="SO-B-B",
                biz_date="2026-10-12",
                qty=10,
                price_cents=1000,
                seed_coverage=False,
            )
            # 基期同期间红冲：原单 SO-B-CAN + 红冲 SO-B-REV（双向抵消，绝不高估基期，Opus P0-3）
            orig_can = _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_a,
                line_cost_cents=600,
                doc_no="SO-B-CAN",
                biz_date="2026-10-15",
                qty=5,
                price_cents=1000,
                seed_coverage=False,
            )
            _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_a,
                line_cost_cents=600,
                doc_no="SO-B-REV",
                biz_date="2026-10-18",
                qty=5,
                price_cents=1000,
                is_reversal=True,
                original_doc_id=orig_can,
                seed_coverage=False,
            )
            # 待确认单（order_status='pending_confirmation'）不得计入（Opus P1-5）
            _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_a,
                line_cost_cents=600,
                doc_no="SO-B-PEND",
                biz_date="2026-10-20",
                qty=50,
                price_cents=1000,
                order_status="pending_confirmation",
                seed_coverage=False,
            )
            # 本期 2026-11：A 卖 22 箱，退货 2 箱 -> 净 20 箱（毛利 8000）；B 卖 10 箱（毛利 1000）
            so_ca = _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_a,
                line_cost_cents=600,
                doc_no="SO-C-A",
                biz_date="2026-11-10",
                qty=22,
                price_cents=1000,
                seed_coverage=False,
            )
            _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_b,
                line_cost_cents=900,
                doc_no="SO-C-B",
                biz_date="2026-11-12",
                qty=10,
                price_cents=1000,
                seed_coverage=False,
            )
            # 独立退货单 std_returns + std_return_lines：扣减 2 箱 A（Opus P0-3）
            ret_id = admin_s.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id, batch_id)"
                    " VALUES (:t, 'RT-C-1', '2026-11-14', '2026-11-14T10:00:00Z', :cid, :b)"
                    " RETURNING return_id"
                ),
                {"t": t, "cid": cid, "b": bid},
            ).scalar()
            admin_s.execute(
                text(
                    "INSERT INTO std_return_lines"
                    " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                    " trade_unit_price_cents, base_unit, base_qty, source_order_id, source_line_id)"
                    " VALUES (:t, :rid, :pid, '箱', 2, 1000, '箱', 2, :soid,"
                    " (SELECT line_id FROM std_sales_order_lines WHERE order_id=:soid))"
                ),
                {"t": t, "rid": int(ret_id), "pid": p_a, "soid": so_ca},
            )
            # 本期 1 小单缺成本商品（金额 500 分，占比 < 5%）
            _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_miss,
                doc_no="SO-C-M",
                biz_date="2026-11-15",
                qty=1,
                price_cents=500,
                seed_coverage=False,
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            rep = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
            assert rep.computable is True
            # 同期间红冲已双向抵消、pending_confirmation 未计入 -> 基期严格为 20000 / 毛利 5000
            assert rep.baseline_sales_cents == 20_000
            assert rep.baseline_gross_margin_cents == 5_000
            # 本期 22-2=20 箱 A + 10 箱 B -> 本期严格为 30000 / 毛利 9000
            assert rep.current_sales_cents == 30_000
            assert rep.current_gross_margin_cents == 9_000
            assert rep.unconfirmed_order_count == 1
            assert rep.excluded_missing_cost_disclosure.current_excluded_sales_cents == 500

            # DataEgressGuard 2.0 必须剥离所有成本/毛利/三因子字段
            guard = DataEgressGuard(
                EgressPolicy(deny_fields={c: frozenset() for c in EgressContext})
            )
            egress_res = rep.to_llm_safe_payload(guard)
            for forbidden_key in (
                "baseline_gross_margin_cents",
                "current_gross_margin_cents",
                "delta_gross_margin_cents",
                "baseline_margin_rate",
                "current_margin_rate",
                "scale_effect_cents",
                "mix_effect_cents",
                "margin_rate_effect_cents",
                "bucket_details",
            ):
                assert forbidden_key not in egress_res.payload

            # Verifier 2.0 校验本地确定性摘要通过（零未核日期或裸数字）
            summary = render_waterfall_summary(rep)
            v_res = verify_text(summary, [rep.to_verifier_facts()])
            assert v_res.ok is True, f"Verifier 拒绝了确定性瀑布摘要: {v_res}"

        # Opus P0-3：未关联原单红冲（original_doc_id IS NULL）必须触发锁定
        with seed.session() as admin_s:
            _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_a,
                line_cost_cents=600,
                doc_no="SO-UNLINKED-REV",
                biz_date="2026-11-19",
                qty=2,
                price_cents=1000,
                is_reversal=True,
                original_doc_id=None,
                seed_coverage=False,
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            rep_unlinked = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
            assert rep_unlinked.computable is False
            assert rep_unlinked.unlinked_reversal_count == 1
            assert rep_unlinked.status == "locked_unlinked_reversal"

        # sales / scm 严禁访问公司级成本与毛利瀑布
        with as_role(t, "rep-a", "sales") as s, pytest.raises(PermissionError, match="无权访问"):
            compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
        with as_role(t, "scm-1", "scm") as s, pytest.raises(PermissionError, match="无权访问"):
            compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )

    def test_opus_round2_return_cross_period_reversal_and_full_coverage_locks(self, seed, as_role):
        """Opus Round-2 P0-A & P1-B 回归：退货跨期红冲必锁、sales_lines 覆盖缺口必锁。"""
        t = seed.tenant_id
        with seed.session() as admin_s:
            bid, cid, p_a, _p_b, _p_miss = _seed_waterfall_world(admin_s, t, "r2")
            _seed_complete_coverage_range(admin_s, t, bid, "2026-10-01", "2026-11-30")
            base_oid = _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_a,
                line_cost_cents=600,
                doc_no="SO-R2-BASE",
                biz_date="2026-10-10",
                qty=10,
                price_cents=1000,
                seed_coverage=False,
            )
            _insert_order_line(
                admin_s,
                t,
                bid,
                cid,
                p_a,
                line_cost_cents=600,
                doc_no="SO-R2-CURR",
                biz_date="2026-11-10",
                qty=12,
                price_cents=1000,
                seed_coverage=False,
            )
            # P0-A：基期退货 R，本期红冲 R' -> 必须触发跨期红冲锁定（绝不静默低估基期）
            ret_orig_id = admin_s.execute(
                text(
                    "INSERT INTO std_returns (tenant_id, doc_no, business_date, posted_at,"
                    " customer_id, reason, is_reversal, batch_id)"
                    " VALUES (:t, 'RT-R2-ORIG', '2026-10-15', '2026-10-15 10:00:00+08',"
                    "         :c, '临期退货', FALSE, :b)"
                    " RETURNING return_id"
                ),
                {"t": t, "c": cid, "b": bid},
            ).scalar_one()
            admin_s.execute(
                text(
                    "INSERT INTO std_return_lines (tenant_id, return_id, product_id,"
                    " trade_qty, trade_unit, base_qty, base_unit, trade_unit_price_cents,"
                    " source_line_id) VALUES (:t, :rid, :p, 1, '箱', 1, '箱', 1000,"
                    " (SELECT line_id FROM std_sales_order_lines WHERE order_id=:oid))"
                ),
                {"t": t, "rid": ret_orig_id, "p": p_a, "oid": base_oid},
            )
            ret_rev_id = admin_s.execute(
                text(
                    "INSERT INTO std_returns (tenant_id, doc_no, business_date, posted_at,"
                    " customer_id, reason, is_reversal, original_doc_id, batch_id)"
                    " VALUES (:t, 'RT-R2-CROSS-REV', '2026-11-05', '2026-11-05 10:00:00+08',"
                    "         :c, '跨月红冲退货', TRUE, :orig, :b)"
                    " RETURNING return_id"
                ),
                {"t": t, "c": cid, "orig": ret_orig_id, "b": bid},
            ).scalar_one()
            admin_s.execute(
                text(
                    "INSERT INTO std_return_lines (tenant_id, return_id, product_id,"
                    " trade_qty, trade_unit, base_qty, base_unit, trade_unit_price_cents,"
                    " source_line_id) VALUES (:t, :rid, :p, 1, '箱', 1, '箱', 1000,"
                    " (SELECT line_id FROM std_sales_order_lines WHERE order_id=:oid))"
                ),
                {"t": t, "rid": ret_rev_id, "p": p_a, "oid": base_oid},
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            rep_ret_cross = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
            assert rep_ret_cross.computable is False
            assert rep_ret_cross.status == "locked_cross_period_reversal"
            assert rep_ret_cross.cross_period_reversal_count == 1
            assert rep_ret_cross.cross_period_reversal_cents == 1000

        # P1-B：sales_lines 同步覆盖为 unknown -> 必须锁定 locked_incomplete_data_coverage
        with seed.session() as admin_s:
            admin_s.execute(
                text(
                    "UPDATE sync_batch_coverage"
                    " SET status = 'unknown', reason = '批次中断'"
                    " WHERE tenant_id = :t AND domain = 'sales_lines'"
                    "   AND business_date = '2026-11-12'"
                ),
                {"t": t},
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            rep_cov = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
            assert rep_cov.computable is False
            assert rep_cov.status == "locked_incomplete_data_coverage"

    def test_fable_codex_wo03_empty_coverage_zero_price_missing_cost_and_hard_cap(
        self, seed, as_role
    ):
        """Fable P1-1/P1-2/P1-3 + Codex P1-6：缺覆盖记录锁死、0价缺成本锁死、超5%硬上限拒收。"""
        # 1) Fable P1-3：传入 max_missing_cost_sales_ratio > 0.05 直接抛 ValueError
        with pytest.raises(ValueError, match="硬上限"):
            compute_gross_margin_waterfall(
                [WaterfallBucketInput("甲牌::KA", 10_000, 4_000)],
                [WaterfallBucketInput("甲牌::KA", 10_000, 4_000)],
                max_missing_cost_sales_ratio=Decimal("1.0"),
            )

        # 2) Fable P1-1 + Codex P1-6：sync_batch_coverage 为空表（未写覆盖记录）时 fail-closed 锁定
        t = seed.tenant_id
        with seed.session() as admin_s:
            bid, cid, p_a, _p_b, p_missing = _seed_waterfall_world(admin_s, t, "cov")
            _insert_order_line(
                admin_s, t, bid, cid, p_a, line_cost_cents=600,
                doc_no="SO-NC-B", biz_date="2026-10-10",
                qty=10, price_cents=1000, seed_coverage=False,
            )
            _insert_order_line(
                admin_s, t, bid, cid, p_a, line_cost_cents=600,
                doc_no="SO-NC-C", biz_date="2026-11-10",
                qty=10, price_cents=1000, seed_coverage=False,
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            rep_nocov = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
            assert rep_nocov.computable is False
            assert rep_nocov.status == "locked_incomplete_data_coverage"

        # 2b) Codex #4：仅补齐下单当日覆盖（其余日历日缺失）-> 仍须 fail-closed 锁定且无绕过开关
        assert (
            "require_complete_coverage"
            not in inspect.signature(compute_gross_margin_waterfall_db).parameters
        )
        with seed.session() as admin_s:
            _seed_complete_coverage(admin_s, t, bid, "2026-10-10")
            _seed_complete_coverage(admin_s, t, bid, "2026-11-10")
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            rep_partial_days = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
            assert rep_partial_days.computable is False
            assert rep_partial_days.status == "locked_incomplete_data_coverage"

        # 3) Fable P1-2：补齐完整全日历日覆盖后注入 0 价缺成本赠品行（销售额占比 0%）-> 仍必须锁定
        with seed.session() as admin_s:
            admin_s.execute(
                text("DELETE FROM sync_batch_coverage WHERE tenant_id = :t"),
                {"t": t},
            )
            _seed_complete_coverage_range(admin_s, t, bid, "2026-10-01", "2026-11-30")
            _insert_order_line(
                admin_s, t, bid, cid, p_missing, doc_no="SO-GIFT-MISS", biz_date="2026-11-10",
                qty=20, price_cents=0, seed_coverage=False,
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            rep_zero_p = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
            assert rep_zero_p.computable is False
            assert rep_zero_p.status == "locked_zero_price_missing_cost"
            miss_disc = rep_zero_p.excluded_missing_cost_disclosure
            assert miss_disc.zero_price_missing_cost_line_count == 1
