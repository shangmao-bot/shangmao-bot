"""V2-WO-02 第一波确定性财务原语契约测试（≥12 个手工验算用例 + Opus 红队回归 + 5 角色 RLS）。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from shangmao.finance.fee_ledger import gross_profit_two_cents, upsert_fee_entry
from shangmao.finance.v2_wave1 import (
    audit_promo_subsidy_double_counting,
    audit_voucher_conservation,
    compute_net_promo_profit_cents,
    evaluate_invoice_discount_policy,
    evaluate_self_funded_campaign_roi,
    upsert_v2_fee_entry,
)
from tests.fixtures.roi_coverage import cover_roi_windows


def _seed_sales_world(session, tenant_id: str, suffix: str = "1") -> tuple[int, int, int, int]:
    """造数助手：创建批次、客户、两个商品（p_ok 成本 600 分，p_zero 成本 0 分占位）。"""
    bid = session.execute(
        text(
            "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
            " VALUES (:t, '2026-11-30T00:00:00Z', 'exp', :h) RETURNING batch_id"
        ),
        {"t": tenant_id, "h": f"fin-hash-{tenant_id}-{suffix}"},
    ).scalar()
    cid = session.execute(
        text(
            "INSERT INTO std_customers (tenant_id, name, customer_role, payment_term_days)"
            " VALUES (:t, :n, 'terminal', 15) RETURNING customer_id"
        ),
        {"t": tenant_id, "n": f"测试门店-{suffix}"},
    ).scalar()
    p_ok = session.execute(
        text(
            "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
            " VALUES (:t, :s, '标准商品', '饮品', 600) RETURNING product_id"
        ),
        {"t": tenant_id, "s": f"SKU-OK-{suffix}"},
    ).scalar()
    p_zero = session.execute(
        text(
            "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
            " VALUES (:t, :s, '零成本占位商品', '饮品', 0) RETURNING product_id"
        ),
        {"t": tenant_id, "s": f"SKU-ZERO-{suffix}"},
    ).scalar()
    assert bid
    assert cid
    assert p_ok
    assert p_zero
    return int(bid), int(cid), int(p_ok), int(p_zero)


def _insert_order_with_line(
    session,
    tenant_id: str,
    batch_id: int,
    customer_id: int,
    product_id: int,
    *,
    doc_no: str,
    biz_date: str,
    qty: int,
    unit_price_cents: int,
    line_cost_cents: int | None = 600,
    is_reversal: bool = False,
    original_doc_id: int | None = None,
) -> int:
    oid = session.execute(
        text(
            "INSERT INTO std_sales_orders"
            " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
            "  delivery_store_id, is_reversal, original_doc_id, batch_id)"
            " VALUES (:t, :d, :dt, '2026-11-20T10:00:00Z', :cid, :cid, :rev, :orig, :b)"
            " RETURNING order_id"
        ),
        {
            "t": tenant_id,
            "d": doc_no,
            "dt": biz_date,
            "cid": customer_id,
            "rev": is_reversal,
            "orig": original_doc_id,
            "b": batch_id,
        },
    ).scalar()
    assert oid is not None
    session.execute(
        text(
            "INSERT INTO std_sales_order_lines"
            " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
            "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
            " VALUES (:t, :oid, :pid, '件', :q, :pr, '件', :q, :cost)"
        ),
        {
            "t": tenant_id,
            "oid": int(oid),
            "pid": product_id,
            "q": qty,
            "pr": unit_price_cents,
            "cost": line_cost_cents,
        },
    )
    return int(oid)


class TestAntiDoubleCounting95Minus100Rule:
    """95 - 100 - 10 + 10 = -5 防重复抵扣纯数学与库内审计回归。"""

    def test_case_01_all_four_booking_paths_converge_to_minus_500_cents(self):
        # 路径 1：费用补偿（book=10000, sale=9500, adv=1000, sub=1000 -> -500）
        r_exp = compute_net_promo_profit_cents(
            sale_price_cents=9500,
            book_cost_cents=10000,
            promo_advance_cents=1000,
            vendor_subsidy_cents=1000,
            unique_offset_target="platform_or_promo_expense",
        )
        assert r_exp.gross_profit_one_cents == -500
        assert r_exp.confirmed_comp_cents == 1000
        assert r_exp.cost_offset_cents == 0
        assert r_exp.net_promo_profit_cents == -500

        # 路径 2：成本冲减（book=10000 -> eff=9000, gp1=+500, comp=0, adv=1000 -> -500）
        r_cost = compute_net_promo_profit_cents(
            sale_price_cents=9500,
            book_cost_cents=10000,
            promo_advance_cents=1000,
            vendor_subsidy_cents=1000,
            unique_offset_target="purchase_cost",
        )
        assert r_cost.effective_cost_cents == 9000
        assert r_cost.gross_profit_one_cents == 500
        assert r_cost.confirmed_comp_cents == 0
        assert r_cost.net_promo_profit_cents == -500

        # 路径 3：净价开票（book_cost_cents=9000 已扣补贴，必须传 book_cost_is_net=True）-> -500
        r_net = compute_net_promo_profit_cents(
            sale_price_cents=9500,
            book_cost_cents=9000,
            promo_advance_cents=1000,
            vendor_subsidy_cents=1000,
            unique_offset_target="purchase_cost",
            subsidy_already_in_book_cost=True,
            book_cost_is_net=True,
        )
        assert r_net.effective_cost_cents == 9000
        assert r_net.cost_offset_cents == 0
        assert r_net.effective_cost_cents == r_net.book_cost_cents - r_net.cost_offset_cents
        assert r_net.pre_deducted_subsidy_disclosure_cents == 1000
        assert r_net.net_promo_profit_cents == -500

        # 路径 4：凭证拆分（600 冲成本 + 400 进费用 -> eff=9400, gp1=+100, net=-500）
        r_split = compute_net_promo_profit_cents(
            sale_price_cents=9500,
            book_cost_cents=10000,
            promo_advance_cents=1000,
            vendor_subsidy_cents=1000,
            unique_offset_target="split_by_voucher_evidence",
            cost_part_cents=600,
            expense_part_cents=400,
        )
        assert r_split.net_promo_profit_cents == -500

    def test_case_02_rejects_negative_cost_and_ambiguous_already_in_book_cost(self):
        # Opus P1：补贴 > 账面成本绝不允许产出负成本
        with pytest.raises(ValueError, match="超过账面成本"):
            compute_net_promo_profit_cents(
                sale_price_cents=1000,
                book_cost_cents=1000,
                promo_advance_cents=0,
                vendor_subsidy_cents=5000,
                unique_offset_target="purchase_cost",
            )
        # Opus P1：subsidy_already_in_book_cost=True 缺 book_cost_is_net=True 直接拒绝
        with pytest.raises(ValueError, match="book_cost_is_net=True"):
            compute_net_promo_profit_cents(
                sale_price_cents=9500,
                book_cost_cents=10000,
                promo_advance_cents=1000,
                vendor_subsidy_cents=1000,
                unique_offset_target="purchase_cost",
                subsidy_already_in_book_cost=True,
            )
        # 拆分不守恒拒绝
        with pytest.raises(ValueError, match="必须等于"):
            compute_net_promo_profit_cents(
                sale_price_cents=9500,
                book_cost_cents=10000,
                promo_advance_cents=1000,
                vendor_subsidy_cents=1000,
                unique_offset_target="split_by_voucher_evidence",
                cost_part_cents=600,
                expense_part_cents=500,
            )

    def test_case_03_write_gate_and_db_double_count_audit_block_one_cent_voucher_bypass(
        self, seed, as_role
    ):
        """Opus P0-2 + P1 写入门禁 + 1分凭证绕过 + 跨行双计 + 净价开票双计全覆盖。"""
        t = seed.tenant_id
        with as_role(t, "fin-1", "finance") as s:
            # 1) 写入门禁直接拦截结构性双计与非规范 period
            with pytest.raises(ValueError, match="purchase_cost"):
                upsert_v2_fee_entry(
                    s,
                    t,
                    "2026-11",
                    "厂家A",
                    "违规行",
                    confirmed_comp_cents=1000,
                    cost_offset_cents=1000,
                    unique_offset_target="purchase_cost",
                )
            with pytest.raises(ValueError, match="YYYY-MM"):
                upsert_v2_fee_entry(s, t, "2026-6", "厂家A", "非规范期")
            with pytest.raises(ValueError, match="超过票面金额"):
                upsert_v2_fee_entry(
                    s,
                    t,
                    "2026-11",
                    "厂家A",
                    "1分凭证塞10万",
                    confirmed_comp_cents=100_000,
                    cost_offset_cents=100_000,
                    voucher_no="V-FAKE-1",
                    voucher_amount_cents=1,
                    unique_offset_target="split_by_voucher_evidence",
                )

        # 2) 用会话临时表模拟历史脏行（严禁对共享库执行 ALTER TABLE DROP/ADD CONSTRAINT）
        with as_role(t, "fin-1", "finance") as s:
            s.execute(
                text(
                    "CREATE TEMP TABLE fin_fee_ledger"
                    " (LIKE public.fin_fee_ledger INCLUDING DEFAULTS INCLUDING IDENTITY)"
                    " ON COMMIT DROP"
                )
            )
            # a) 1分凭证绕过 PoC（Opus P0-2）
            s.execute(
                text(
                    "INSERT INTO fin_fee_ledger"
                    " (tenant_id, period, counterparty, item_name, confirmed_comp_cents,"
                    "  advanced_cents, cost_offset_cents, voucher_no, voucher_amount_cents,"
                    "  unique_offset_target)"
                    " VALUES (:t, '2026-11', '厂家A', '1分凭证双计', 1000, 1000, 1000,"
                    "  'V-1CENT', 1, 'split_by_voucher_evidence')"
                ),
                {"t": t},
            )
            # b) 净价开票已冲成本仍挂确认补偿（Opus P1）
            s.execute(
                text(
                    "INSERT INTO fin_fee_ledger"
                    " (tenant_id, period, counterparty, item_name, confirmed_comp_cents,"
                    "  advanced_cents, cost_offset_cents, unique_offset_target,"
                    "  subsidy_already_in_book_cost)"
                    " VALUES (:t, '2026-11', '厂家B', '净价开票双计', 1000, 0, 0,"
                    "  'platform_or_promo_expense', TRUE)"
                ),
                {"t": t},
            )
            # c) 跨行双计：同一 1000 分凭证 V-CROSS，行1冲成本1000，行2挂补偿1000
            s.execute(
                text(
                    "INSERT INTO fin_fee_ledger"
                    " (tenant_id, period, counterparty, item_name, confirmed_comp_cents,"
                    "  advanced_cents, cost_offset_cents, voucher_no, voucher_amount_cents,"
                    "  unique_offset_target)"
                    " VALUES"
                    " (:t, '2026-11', '厂家C', '跨行冲成本', 0, 0, 1000,"
                    "  'V-CROSS', 1000, 'purchase_cost'),"
                    " (:t, '2026-11', '厂家C', '跨行挂补偿', 1000, 0, 0,"
                    "  'V-CROSS', 1000, 'platform_or_promo_expense')"
                ),
                {"t": t},
            )
            # d) 纯补偿跨行超配（Opus 二轮 PoC：1 分凭证两行各挂 1 分补偿，sum_off=0）
            s.execute(
                text(
                    "INSERT INTO fin_fee_ledger"
                    " (tenant_id, period, counterparty, item_name, confirmed_comp_cents,"
                    "  advanced_cents, cost_offset_cents, voucher_no, voucher_amount_cents,"
                    "  unique_offset_target)"
                    " VALUES"
                    " (:t, '2026-11', '厂家D', '纯补偿超配1', 1, 0, 0,"
                    "  'V-PURE-1C', 1, 'platform_or_promo_expense'),"
                    " (:t, '2026-11', '厂家D', '纯补偿超配2', 1, 0, 0,"
                    "  'V-PURE-1C', 1, 'platform_or_promo_expense')"
                ),
                {"t": t},
            )

            rep = audit_promo_subsidy_double_counting(
                s, t, "2026-11", gross_profit_one_cents=500
            )
            assert rep.empty_scope is False
            assert rep.violation_count == 5
            codes = {v.rule_code for v in rep.violations}
            assert codes == {
                "split_exceeds_voucher_amount",
                "comp_on_already_net_cost",
                "cross_row_voucher_double_count",
            }
            assert rep.suspected_double_count_cents == 3002
            # raw=500+3002-1000=2502；safe=500+0-1000=-500（彻底防虚增）
            assert rep.raw_gross_profit_two_cents == 2502
            assert rep.safe_gross_profit_two_cents == -500

            # 空期间必标 empty_scope=True（Opus P1）
            empty_rep = audit_promo_subsidy_double_counting(s, t, "2026-01", 0)
            assert empty_rep.empty_scope is True
            assert any("empty_scope=True" in d for d in empty_rep.disclosures)


class TestVoucherConservation:
    """凭证守恒校验与三态可见性防假平回归。"""

    def test_case_04_balanced_imbalanced_and_indeterminate_visibility(self, seed, as_role):
        t = seed.tenant_id
        with as_role(t, "fin-1", "finance") as s:
            # 1) 多行合计精确守恒的 split 凭证（600+400 = 1000）
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "厂家甲",
                "搭赠拆单1",
                confirmed_comp_cents=400,
                cost_offset_cents=600,
                voucher_no="V-OK-1000",
                voucher_amount_cents=1000,
                unique_offset_target="split_by_voucher_evidence",
            )
            # 2) 少分凭证（allocated 700 < 1000）
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "厂家乙",
                "少分条目",
                cost_offset_cents=700,
                voucher_no="V-UNDER",
                voucher_amount_cents=1000,
                unique_offset_target="purchase_cost",
            )
            # 3) 头金额冲突凭证
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "厂家丙",
                "冲突1",
                cost_offset_cents=500,
                voucher_no="V-CONFLICT",
                voucher_amount_cents=1000,
                unique_offset_target="purchase_cost",
            )
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "厂家丙",
                "冲突2",
                cost_offset_cents=500,
                voucher_no="V-CONFLICT",
                voucher_amount_cents=1200,
                unique_offset_target="purchase_cost",
            )

            rep = audit_voucher_conservation(s, t)
            assert [v.voucher_no for v in rep.balanced_vouchers] == ["V-OK-1000"]
            imb = {v.voucher_no: v for v in rep.imbalanced_vouchers}
            assert "under_allocation" in imb["V-UNDER"].anomaly_codes
            assert imb["V-UNDER"].delta_cents == -300
            assert "header_conflict" in imb["V-CONFLICT"].anomaly_codes

            # 期望行数不匹配 -> indeterminate（绝不假平，Opus P1）
            ind_rep = audit_voucher_conservation(
                s, t, voucher_no="V-OK-1000", expected_row_counts={"V-OK-1000": 2}
            )
            assert len(ind_rep.balanced_vouchers) == 0
            assert len(ind_rep.indeterminate_vouchers) == 1
            assert ind_rep.indeterminate_vouchers[0].status == "indeterminate"
            assert "partial_visibility_suspected" in ind_rep.indeterminate_vouchers[0].anomaly_codes

        # 非全量台账角色（ops）即使看到 1 行凑平也不能输出 balanced=True（Opus P1）
        with as_role(t, "ops-1", "ops") as s:
            ops_rep = audit_voucher_conservation(s, t, voucher_no="V-OK-1000")
            assert len(ops_rep.balanced_vouchers) == 0
            assert len(ops_rep.indeterminate_vouchers) == 1
            assert ops_rep.indeterminate_vouchers[0].balanced is False


class TestInvoiceDiscountPolicyFourEnums:
    """4 种票面折让政策口径与 mixed 强制双部拆分回归。"""

    def test_case_05_all_four_invoice_discount_enums(self):
        # 1) prior_discount_pool_redemption：绝不降当单成本，池兑现单列披露
        d_pool = evaluate_invoice_discount_policy(
            "prior_discount_pool_redemption",
            sale_price_cents=9500,
            book_cost_cents=10000,
            policy_discount_cents=1500,
            policy_verified=True,
        )
        assert d_pool.net_cost_cents == 10000
        assert d_pool.net_inversion_locked is False
        assert d_pool.is_net_inversion is True
        assert any("绝不冲减当单净成本" in x for x in d_pool.disclosures)

        # 2) current_order_price_support：核验通过才反算，未核验锁定
        d_cur_ok = evaluate_invoice_discount_policy(
            "current_order_price_support",
            sale_price_cents=9500,
            book_cost_cents=10000,
            policy_discount_cents=800,
            policy_verified=True,
        )
        assert d_cur_ok.net_cost_cents == 9200
        assert d_cur_ok.net_inversion_locked is False
        assert d_cur_ok.is_net_inversion is False

        d_cur_lock = evaluate_invoice_discount_policy(
            "current_order_price_support",
            sale_price_cents=9500,
            book_cost_cents=10000,
            policy_discount_cents=800,
            policy_verified=False,
        )
        assert d_cur_lock.net_inversion_locked is True
        assert d_cur_lock.net_cost_cents is None

        # 3) mixed_by_policy：只给总折让不拆分 -> 锁定；拆出当单 500 + 池 1500 -> 仅扣 500
        d_mix_lock = evaluate_invoice_discount_policy(
            "mixed_by_policy",
            sale_price_cents=9500,
            book_cost_cents=10000,
            policy_discount_cents=2000,
            policy_verified=True,
        )
        assert d_mix_lock.net_inversion_locked is True
        assert d_mix_lock.net_cost_cents is None

        d_mix_ok = evaluate_invoice_discount_policy(
            "mixed_by_policy",
            sale_price_cents=9500,
            book_cost_cents=10000,
            policy_discount_cents=2000,
            current_order_part_cents=500,
            pool_part_cents=1500,
            policy_verified=True,
        )
        assert d_mix_ok.net_inversion_locked is False
        assert d_mix_ok.net_cost_cents == 9500
        assert d_mix_ok.net_inversion_cents == 0
        assert d_mix_ok.is_net_inversion is False

        # 4) source_unverified：永锁
        d_unv = evaluate_invoice_discount_policy(
            "source_unverified",
            sale_price_cents=9500,
            book_cost_cents=10000,
            policy_discount_cents=800,
            policy_verified=True,
        )
        assert d_unv.net_inversion_locked is True
        assert d_unv.net_cost_cents is None
        assert d_unv.is_net_inversion is None


class TestSelfFundedCampaignROIAndRLS:
    """自费活动 ROI 手工验算 + 全部 Opus 守卫（空基期/0成本/跨期红冲/共同KA）+ 5角色 RLS。"""

    def test_case_06_deterministic_roi_with_shared_ka_isolation_and_t_plus_3(self, seed, as_role):
        t = seed.tenant_id
        with seed.session() as admin_s:
            bid, cid, p_ok, _p_zero = _seed_sales_world(admin_s, t, "roi")
            # 基期 10 天卖 10 件 @ 1000 分（成本 600 分）-> 毛利 4000 分 -> 日均毛利 400 分
            _insert_order_with_line(
                admin_s,
                t,
                bid,
                cid,
                p_ok,
                doc_no="SO-BASE",
                biz_date="2026-10-05",
                qty=10,
                unit_price_cents=1000,
            )
            # 活动期 2026-11-01..2026-11-05：卖 20 件 @ 1000 分
            _insert_order_with_line(
                admin_s,
                t,
                bid,
                cid,
                p_ok,
                doc_no="SO-CAMP",
                biz_date="2026-11-03",
                qty=20,
                unit_price_cents=1000,
            )
            # T+3 复盘期 2026-11-06..2026-11-08（3 天）：卖 8 件 @ 1000 分 -> 毛利 3200 分
            # 对比基期 3 天预期毛利 400*3=1200 -> 复盘毛利增量 = 2000 分
            _insert_order_with_line(
                admin_s,
                t,
                bid,
                cid,
                p_ok,
                doc_no="SO-REV",
                biz_date="2026-11-07",
                qty=8,
                unit_price_cents=1000,
            )
            cover_roi_windows(admin_s, t, bid)
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            # 活动自费净投入：垫付 1500 - 补偿 500 = 1000 分 -> ROI = 2000 / 1000 = 2.0
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "活动自费",
                "端架陈列",
                advanced_cents=1500,
                confirmed_comp_cents=500,
                campaign_id="CAMP-11",
                voucher_no="V-CAMP-11",
                voucher_amount_cents=500,
                evidence_status="complete",
                unique_offset_target="platform_or_promo_expense",
            )
            # 共同 KA 费用：垫付 9000、补偿 1000 -> 必须 100% 隔离进披露桶，绝不摊进 ROI
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "KA总部",
                "年度共同条码费",
                advanced_cents=9000,
                confirmed_comp_cents=1000,
                campaign_id="CAMP-11",
                is_shared_ka_fee=True,
                unique_offset_target="platform_or_promo_expense",
            )

            rep = evaluate_self_funded_campaign_roi(
                s,
                t,
                campaign_id="CAMP-11",
                product_ids=[p_ok],
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-10-01", "2026-10-10"),
                roi_health_line=Decimal("1.5"),
                t_plus_days=3,
            )
            assert rep.seasonal_factor_applied is False
            assert rep.self_funded_net_investment_cents == 1000
            assert rep.unallocated_shared_ka_fee_cents == 9000
            assert rep.unallocated_shared_ka_comp_cents == 1000
            assert rep.review_uplift_gross_profit_cents == 2000
            assert rep.roi == Decimal("2")
            assert rep.health_status == "healthy"
            whole = evaluate_self_funded_campaign_roi(
                s, t, campaign_id="CAMP-11",
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-10-01", "2026-10-10"),
                roi_health_line=Decimal("1.5"),
            )
            assert whole.roi is None
            assert whole.health_status == "not_computable_missing_scope"
            assert whole.review_uplift_gross_profit_cents == 2000

            # 未配置健康线 -> unconfigured_threshold；健康线 3.0 -> below_health_line
            rep_unconf = evaluate_self_funded_campaign_roi(
                s,
                t,
                campaign_id="CAMP-11",
                product_ids=[p_ok],
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-10-01", "2026-10-10"),
            )
            assert rep_unconf.health_status == "unconfigured_threshold"
            rep_low = evaluate_self_funded_campaign_roi(
                s,
                t,
                campaign_id="CAMP-11",
                product_ids=[p_ok],
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-10-01", "2026-10-10"),
                roi_health_line=Decimal("3.0"),
            )
            assert rep_low.health_status == "below_health_line"

    def test_case_07_opus_p0_empty_baseline_zero_cost_and_cross_period_reversal_all_lock_roi(
        self, seed, as_role
    ):
        t = seed.tenant_id
        with seed.session() as admin_s:
            bid, cid, p_ok, p_zero = _seed_sales_world(admin_s, t, "lock")
            _insert_order_with_line(
                admin_s,
                t,
                bid,
                cid,
                p_ok,
                doc_no="SO-C1",
                biz_date="2026-11-02",
                qty=5,
                unit_price_cents=1000,
            )
            rev_orig = _insert_order_with_line(
                admin_s,
                t,
                bid,
                cid,
                p_ok,
                doc_no="SO-R1",
                biz_date="2026-11-07",
                qty=10,
                unit_price_cents=1000,
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "活动自费",
                "端架费",
                advanced_cents=1000,
                campaign_id="CAMP-LOCK",
                unique_offset_target="platform_or_promo_expense",
            )
            # 1) 基期为空 -> 必锁定 not_computable_missing_baseline，绝不假算正 ROI（Opus P0-1）
            r_empty = evaluate_self_funded_campaign_roi(
                s,
                t,
                campaign_id="CAMP-LOCK",
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-09-01", "2026-09-10"),
                roi_health_line=Decimal("1.0"),
            )
            assert r_empty.roi is None
            assert r_empty.health_status == "not_computable_missing_baseline"

        # 2) 补齐基期，塞一条 0 成本占位商品 -> 必锁定 not_computable_missing_cost（Opus P1）
        with seed.session() as admin_s:
            _insert_order_with_line(
                admin_s,
                t,
                bid,
                cid,
                p_ok,
                doc_no="SO-B1",
                biz_date="2026-09-05",
                qty=5,
                unit_price_cents=1000,
            )
            _insert_order_with_line(
                admin_s,
                t,
                bid,
                cid,
                p_zero,
                line_cost_cents=0,
                doc_no="SO-ZERO",
                biz_date="2026-11-03",
                qty=5,
                unit_price_cents=1000,
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            r_zero = evaluate_self_funded_campaign_roi(
                s,
                t,
                campaign_id="CAMP-LOCK",
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-09-01", "2026-09-10"),
            )
            assert r_zero.roi is None
            assert r_zero.zero_cost_line_count == 1
            assert r_zero.health_status == "not_computable_missing_cost"

        # 3) 删去零成本行，复盘期后插入对 SO-R1 跨期红冲 -> 锁定 post_review_reversal（Opus P1）
        with seed.session() as admin_s:
            admin_s.execute(
                text("DELETE FROM std_sales_orders WHERE tenant_id = :t AND doc_no = 'SO-ZERO'"),
                {"t": t},
            )
            _insert_order_with_line(
                admin_s,
                t,
                bid,
                cid,
                p_ok,
                doc_no="SO-REV-POST",
                biz_date="2026-11-15",
                qty=10,
                unit_price_cents=1000,
                is_reversal=True,
                original_doc_id=rev_orig,
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            r_rev = evaluate_self_funded_campaign_roi(
                s,
                t,
                campaign_id="CAMP-LOCK",
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-09-01", "2026-09-10"),
            )
            assert r_rev.roi is None
            assert r_rev.cross_period_reversal_count == 1
            assert r_rev.health_status == "not_computable_post_review_reversal"

    def test_case_08_five_role_rls_cross_tenant_and_v12_backward_compat(self, seed, as_role):
        """5 角色 RLS 渗透 + 跨租户隔离 + V1.2 fee_ledger.py 100% 兼容回归。"""
        t1 = seed.tenant_id
        t2 = f"{t1}-other"

        # V1.2 入口在 0014 迁移后仍 100% 正常
        with as_role(t1, "fin-1", "finance") as s:
            eid_v12 = upsert_fee_entry(
                s,
                t1,
                "2026-11",
                "老厂家",
                "V1.2兼容返利",
                confirmed_comp_cents=2000,
                advanced_cents=500,
            )
            upsert_fee_entry(
                s,
                t1,
                "2026-11",
                "老厂家",
                "V1.2兼容冲减",
                cost_offset_cents=300,
            )
            assert eid_v12 > 0
            gp2, off = gross_profit_two_cents(s, t1, "2026-11", gross_profit_one_cents=10_000)
            assert gp2 == 11_500
            assert off == 300

        with as_role(t2, "fin-2", "finance") as s2:
            upsert_v2_fee_entry(
                s2,
                t2,
                "2026-11",
                "异租户厂家",
                "异租户绝密费用",
                confirmed_comp_cents=999_000,
                voucher_no="V-T2",
                voucher_amount_cents=999_000,
                unique_offset_target="platform_or_promo_expense",
            )

        # boss / finance / ops / scm 仅见本租户，绝不见 t2
        for role_name, uid in (
            ("boss", "boss-1"),
            ("finance", "fin-1"),
            ("ops", "ops-1"),
            ("scm", "scm-1"),
        ):
            with as_role(t1, uid, role_name) as s:
                rep = audit_voucher_conservation(s, t1)
                assert all(
                    v.voucher_no != "V-T2"
                    for v in (
                        *rep.balanced_vouchers,
                        *rep.imbalanced_vouchers,
                        *rep.indeterminate_vouchers,
                    )
                )

        # sales 角色无权读取 fin_fee_ledger（PostgreSQL 权限硬拒绝）
        with as_role(t1, "rep-a", "sales") as s, pytest.raises(ProgrammingError):
            audit_voucher_conservation(s, t1)

        # 缺失 RLS 上下文裸会话必抛 PermissionError
        with seed.session() as bare_s, pytest.raises(PermissionError, match="RLS 会话上下文缺失"):
            audit_voucher_conservation(bare_s, t1)

    def test_fable_p1_shared_ka_excluded_from_gp2_and_roi_deducts_same_window_rev_and_returns(
        self, seed, as_role
    ):
        """Fable P1-1/P1-2/P1-3：双计隔离共同 KA；ROI 扣同窗红冲、退货并支持商品范围过滤。"""
        t = seed.tenant_id
        with seed.session() as admin_s:
            bid, cid, p_ok, _p_zero = _seed_sales_world(admin_s, t, "fable")
            p_other = admin_s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-OTHER', '无关品', '零食', 500) RETURNING product_id"
                ),
                {"t": t},
            ).scalar()
            assert p_other is not None
            # 基期（10-01..10-10）：p_ok 10件@1000（成本600，毛利4000 -> 日均400）；无关品 100件
            _insert_order_with_line(
                admin_s, t, bid, cid, p_ok, doc_no="SO-F-BASE", biz_date="2026-10-05",
                qty=10, unit_price_cents=1000,
            )
            _insert_order_with_line(
                admin_s, t, bid, cid, int(p_other), doc_no="SO-F-BASE-OTH", biz_date="2026-10-05",
                qty=100, unit_price_cents=2000, line_cost_cents=500,
            )
            # 活动期（11-01..11-05）：p_ok 20件
            _insert_order_with_line(
                admin_s, t, bid, cid, p_ok, doc_no="SO-F-CAMP", biz_date="2026-11-02",
                qty=20, unit_price_cents=1000,
            )
            # 复盘期（11-06..11-08，3天）：
            # 1) 正常单 10件 -> 净销 10000，毛利 4000
            _insert_order_with_line(
                admin_s, t, bid, cid, p_ok, doc_no="SO-F-REV-OK", biz_date="2026-11-07",
                qty=10, unit_price_cents=1000,
            )
            # 2) 同窗红冲单 5件（原单 11-06，红冲 11-07）-> 对称全额剔除，不虚增复盘毛利
            rev_orig = _insert_order_with_line(
                admin_s, t, bid, cid, p_ok, doc_no="SO-F-REV-CXL-ORIG", biz_date="2026-11-06",
                qty=5, unit_price_cents=1000,
            )
            _insert_order_with_line(
                admin_s, t, bid, cid, p_ok, doc_no="SO-F-REV-CXL", biz_date="2026-11-07",
                qty=5, unit_price_cents=1000, is_reversal=True, original_doc_id=rev_orig,
            )
            # 3) 同窗退货 2件 @ 1000（成本 600 -> 扣净销 2000，扣毛利 800）-> 复盘净毛利 = 3200
            ret_id = admin_s.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  is_reversal, batch_id)"
                    " VALUES (:t, 'RT-F-1', '2026-11-08', '2026-11-08T10:00:00Z',"
                    "  :cid, FALSE, :b) RETURNING return_id"
                ),
                {"t": t, "cid": cid, "b": bid},
            ).scalar()
            admin_s.execute(
                text(
                    "INSERT INTO std_return_lines"
                    " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, source_line_id)"
                    " VALUES (:t, :rid, :pid, '件', 2, 1000, '件', 2,"
                    " (SELECT l.line_id FROM std_sales_order_lines l"
                    " JOIN std_sales_orders o ON o.order_id = l.order_id"
                    " AND o.tenant_id = l.tenant_id"
                    " WHERE o.tenant_id = :t AND o.doc_no = 'SO-F-REV-OK'))"
                ),
                {"t": t, "rid": ret_id, "pid": p_ok},
            )
            cover_roi_windows(admin_s, t, bid)
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            upsert_v2_fee_entry(
                s, t, "2026-11", "活动自费", "陈列费",
                advanced_cents=1000, confirmed_comp_cents=0, campaign_id="CAMP-F",
                voucher_no="V-CAMP-F", voucher_amount_cents=1000, evidence_status="complete",
                unique_offset_target="platform_or_promo_expense",
            )
            upsert_v2_fee_entry(
                s, t, "2026-11", "KA总部", "共同进场费",
                advanced_cents=50_000, confirmed_comp_cents=10_000, campaign_id="CAMP-F",
                is_shared_ka_fee=True, unique_offset_target="platform_or_promo_expense",
            )
            # 1) Fable P1-1：双计审计必须隔离 is_shared_ka_fee=True，仅扣非共享垫付 1000
            dc_rep = audit_promo_subsidy_double_counting(
                s, t, "2026-11", gross_profit_one_cents=5000
            )
            assert dc_rep.raw_gross_profit_two_cents == 4000
            assert dc_rep.safe_gross_profit_two_cents == 4000
            assert any("共同 KA 费用" in d for d in dc_rep.disclosures)

            # 2) Fable P1-2/P1-3：限定 product_ids=[p_ok] 后复盘毛利 = 4000 - 800 = 3200，
            #    增量 = 3200 - 400*3 = 2000，ROI = 2000 / 1000 = 2.0
            roi_rep = evaluate_self_funded_campaign_roi(
                s, t, campaign_id="CAMP-F",
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-10-01", "2026-10-10"),
                roi_health_line=Decimal("1.5"),
                t_plus_days=3,
                product_ids=[p_ok],
            )
            assert roi_rep.review.net_sales_cents == 8000
            assert roi_rep.review.gross_profit_cents == 3200
            assert roi_rep.review_uplift_gross_profit_cents == 2000
            assert roi_rep.roi == Decimal("2")
            assert roi_rep.health_status == "healthy"

        # 3) Codex #3：即使指定 product_ids，无明细单头退货无法归属商品，ROI 仍必须 fail-closed 锁定
        with seed.session() as admin_s:
            admin_s.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  header_return_amount_cents, is_reversal, batch_id)"
                    " VALUES (:t, 'RT-HDR-UNATTR', '2026-11-08', '2026-11-08T12:00:00Z',"
                    "  :cid, 1500, FALSE, :b)"
                ),
                {"t": t, "cid": cid, "b": bid},
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            roi_hdr_locked = evaluate_self_funded_campaign_roi(
                s, t, campaign_id="CAMP-F",
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-10-01", "2026-10-10"),
                roi_health_line=Decimal("1.5"),
                t_plus_days=3,
                product_ids=[p_ok],
            )
            assert roi_hdr_locked.roi is None
            assert roi_hdr_locked.health_status == "not_computable_missing_cost"

        # 4) Round-3 Fable D P1-2：header_return_amount_cents=NULL 的无明细单头退货仍须锁定 ROI
        with seed.session() as admin_s:
            admin_s.execute(
                text(
                    "UPDATE std_returns SET header_return_amount_cents = NULL"
                    " WHERE tenant_id = :t AND doc_no = 'RT-HDR-UNATTR'"
                ),
                {"t": t},
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            roi_null_hdr = evaluate_self_funded_campaign_roi(
                s, t, campaign_id="CAMP-F",
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-10-01", "2026-10-10"),
                roi_health_line=Decimal("1.5"),
                t_plus_days=3,
                product_ids=[p_ok],
            )
            assert roi_null_hdr.roi is None
            assert roi_null_hdr.health_status == "not_computable_missing_cost"

        # 5) Round-3 Fable D P1-1：删除单头退货后插入无明细跨期红冲单，传 product_ids 仍须锁定红冲
        with seed.session() as admin_s:
            admin_s.execute(
                text("DELETE FROM std_returns WHERE tenant_id = :t AND doc_no = 'RT-HDR-UNATTR'"),
                {"t": t},
            )
            orig_id = admin_s.execute(
                text(
                    "SELECT order_id FROM std_sales_orders"
                    " WHERE tenant_id = :t AND doc_no = 'SO-F-CAMP'"
                ),
                {"t": t},
            ).scalar_one()
            admin_s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, is_reversal, original_doc_id, batch_id)"
                    " VALUES (:t, 'SO-HDR-POST-REV', '2026-11-15', '2026-11-15T10:00:00Z',"
                    "  :cid, :cid, TRUE, :orig, :b)"
                ),
                {"t": t, "cid": cid, "orig": orig_id, "b": bid},
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            roi_post_rev = evaluate_self_funded_campaign_roi(
                s, t, campaign_id="CAMP-F",
                campaign_period=("2026-11-01", "2026-11-05"),
                baseline_period=("2026-10-01", "2026-10-10"),
                roi_health_line=Decimal("1.5"),
                t_plus_days=3,
                product_ids=[p_ok],
            )
            assert roi_post_rev.roi is None
            assert roi_post_rev.cross_period_reversal_count == 1
            assert roi_post_rev.health_status == "not_computable_post_review_reversal"
