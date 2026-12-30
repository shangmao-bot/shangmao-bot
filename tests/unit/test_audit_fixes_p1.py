"""审计补修回归：第二节五组业务场景按同一业务口径复验（Codex 2026-11-25）。

1. 全退：对账/问答/早会/晚报同一净额口径；
2. 连续两日库存快照不重复累加；
3. 跨批收款核销不翻倍；
4. 缺成本：毛利一剔除该行并披露收入；
5. 回补更正 + 冻结防覆盖：冻结值不可静默改，披露后新旧两数与变动原单可查。
"""

from __future__ import annotations

import os
from copy import deepcopy
from datetime import date

import pytest
from sqlalchemy import text

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.reconcile import metrics
from shangmao.reconcile.freeze import FrozenConflict, freeze_period, recalc_and_disclose
from shangmao.sales.briefing import build_evening_summary, build_morning_briefing
from shangmao.semantic.registry import run_query
from tests.fixtures import golden_erp_cases as G

pytestmark = pytest.mark.unit


def _import(seed, tables: dict, batch_hash: str) -> None:
    pkg = StandardPackage(
        tenant_id=seed.tenant_id, batch_hash=batch_hash,
        data_cutoff_at="2026-11-24T23:59:59+08:00", exporter_name="audit",
        tables=tables,
    )
    with seed.session() as s:
        import_package(s, pkg)
        s.commit()


class TestCase02UnifiedNetSales:
    """11-3 售 500，11-5 全退：四个出口必须同口径。"""

    def test_all_surfaces_agree(self, seed):
        _import(seed, dict(G.CASE_02_FULL_RETURN["tables"]), "aud-02")
        t = seed.tenant_id
        with seed.session() as s:
            # 对账口径（月度）
            assert metrics.net_sales_cents(s, t, "2026-11-01", "2026-12-01") == 0
            # 5 日当日口径：-500
            assert metrics.net_sales_cents(s, t, "2026-11-05", "2026-11-06") == -500_00
            # 退货记录只能证明退货发生。先验证未确认当天零销售时不发布净额。
            assert not metrics.return_coverage_for_period(
                s, t, "2026-11-05", "2026-11-06"
            )["complete"]
            ev = build_evening_summary(s, t, date(2026, 11, 5), cutoff_at="2026-11-05 21:00")
            assert ev.net_sales_cents is None
            s.execute(text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, batch_id, 'sales_lines', '2026-11-05', 'complete'"
                " FROM std_returns WHERE tenant_id = :t AND doc_no = 'R-102'"
            ), {"t": t})
            s.commit()
            # 问答口径（白名单模板）—— 须走 rls 会话（模板内有 current_setting）
        from shangmao.db.engine import make_engine
        from shangmao.db.session import rls_session
        engine = make_engine(os.environ["SMB_DATABASE_URL"])
        with rls_session(t, "boss-audit", "boss", engine=engine) as s:
            rows = run_query(s, "period_net_sales",
                             {"period_start": "2026-11-01", "period_end": "2026-12-01"})
            assert rows[0]["net_sales_cents"] == 0  # 问答月度口径
            rows5 = run_query(s, "period_net_sales",
                              {"period_start": "2026-11-05", "period_end": "2026-11-06"})
            assert rows5[0]["net_sales_cents"] == -500_00  # 问答当日口径
        with seed.session() as s:
            # 晚报（11-5 当日）：-500
            ev = build_evening_summary(s, t, date(2026, 11, 5), cutoff_at="2026-11-05 21:00")
            assert ev.net_sales_cents == -500_00
            # 早会趋势：11-6 看的 7 天窗口含 11-3 销售 +500 与 11-5 退货 -500 -> 0
            mb = build_morning_briefing(s, t, date(2026, 11, 6), [],
                                        cutoff_at="2026-11-06 08:00")
            cur_total = sum(tr.current_cents for tr in mb.trends)
            assert cur_total == 0
            # 11-4 看的窗口只有销售、退货未发生 -> +500
            mb4 = build_morning_briefing(s, t, date(2026, 11, 4), [],
                                         cutoff_at="2026-11-04 08:00")
            assert sum(tr.current_cents for tr in mb4.trends) == 500_00

    def test_return_in_window_without_sale(self, seed):
        tables = deepcopy(G.CASE_02_FULL_RETURN["tables"])
        tables["sales_orders"][0]["business_date"] = "2026-10-15"
        _import(seed, tables, "aud-return-only")
        with seed.session() as session:
            briefing = build_morning_briefing(
                session, seed.tenant_id, date(2026, 11, 6), [], cutoff_at="2026-11-06 08:00")
            assert [row.current_cents for row in briefing.trends] == [-500_00]


class TestCase07InventoryNoDoubleCount:
    def test_two_days_snapshots_not_additive(self, seed):
        tables = dict(G.CASE_07_CROSS_WAREHOUSE["tables"])
        _import(seed, tables, "aud-07a")
        # 次日同样快照（成本不变）
        tables2 = dict(tables)
        tables2["inventory_snapshots"] = [
            {**r, "snapshot_date": "2026-11-25"}
            for r in tables["inventory_snapshots"]
        ]
        _import(seed, tables2, "aud-07b")
        with seed.session() as s:
            value, missing = metrics.inventory_value_cents(s, seed.tenant_id)
            assert value == 150_00  # 手算：(10+20)×5.00，两天快照不叠加
            assert missing == 0


class TestCase08CrossBatchAllocation:
    def test_allocations_not_duplicated_across_batches(self, seed):
        tables = dict(G.CASE_08_ONE_PAYMENT_MULTI_ORDER["tables"])
        _import(seed, tables, "aud-08a")
        # 次批快照仍包含同一收款和两条分摊（换批次号）
        _import(seed, tables, "aud-08b")
        with seed.session() as s:
            alloc = s.execute(
                text("SELECT SUM(amount_cents) FROM std_payment_allocations"
                     " WHERE tenant_id = :t"),
                {"t": seed.tenant_id},
            ).scalar()
            assert int(alloc) == 300_00  # 手算：120+180，不翻倍

    def test_later_allocation_for_existing_payment_and_orders(self, seed):
        first = deepcopy(G.CASE_08_ONE_PAYMENT_MULTI_ORDER["tables"])
        later = first["payment_allocations"].pop()
        _import(seed, first, "aud-08-partial")
        # 后一批只带新增的分摊，父单已在前一批落库。
        _import(seed, {"payment_allocations": [later]}, "aud-08-later")
        _import(seed, G.CASE_08_ONE_PAYMENT_MULTI_ORDER["tables"], "aud-08-repeat")
        with seed.session() as session:
            rows = session.execute(text(
                "SELECT amount_cents FROM std_payment_allocations WHERE tenant_id = :t"
                " ORDER BY amount_cents"), {"t": seed.tenant_id}).scalars().all()
            assert rows == [120_00, 180_00]


def _cover_november(session, tenant_id: str, tag: str) -> None:
    bid = int(
        session.execute(
            text(
                "INSERT INTO sync_batches"
                " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, '2026-11-30T23:59:59+08:00', 'audit', :h)"
                " RETURNING batch_id"
            ),
            {"t": tenant_id, "h": f"cov-nov-{tag}-{tenant_id}"},
        ).scalar_one()
    )
    session.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, d, day::date, 'complete', 'full Nov coverage'"
            " FROM (VALUES ('sales_lines'), ('returns')) AS domains(d)"
            " CROSS JOIN generate_series(DATE '2026-11-01', DATE '2026-11-30', '1 day') AS day"
        ),
        {"t": tenant_id, "b": bid},
    )


class TestCase09MissingCost:
    def test_gp1_excludes_missing_cost_line(self, seed):
        case09_tables = {**deepcopy(G.CASE_09_MISSING_COST_DEGRADE["tables"]), "returns": []}
        _import(seed, case09_tables, "aud-09")
        with seed.session() as s:
            _cover_november(s, seed.tenant_id, "case09")
            assert metrics.net_sales_cents(s, seed.tenant_id,
                                           "2026-11-01", "2026-12-01") == 200_00
            gp1, missing, missing_rev = metrics.gross_profit_one_cents(
                s, seed.tenant_id, "2026-11-01", "2026-12-01")
            assert gp1 == 0
            assert missing == 1
            assert missing_rev == 200_00
            freeze_period(s, seed.tenant_id, "gross_profit_one", "2026-11",
                          "2026-11-01", "2026-12-01", "2026-11-30T23:59:59+08:00")
            frozen = s.execute(text(
                "SELECT value_cents, cost_coverage FROM metric_frozen_snapshots"
                " WHERE tenant_id = :t"), {"t": seed.tenant_id}).one()
            assert frozen[0] == 0
            cov = dict(frozen[1])
            period_cov = cov.pop("period_coverage")
            assert cov == {
                "missing_cost_lines": 1,
                "excluded_revenue_cents": 200_00,
                "covered_cost_lines": 0,
                "all_cost_missing": True,
            }
            assert period_cov["start"] == "2026-11-01"
            assert period_cov["end"] == "2026-12-01"
            assert len(period_cov["coverage_ids"]) == 60


class TestCaseBackfillAndFreeze:
    def test_backfill_keeps_std_and_freeze_never_silent_overwrite(self, seed):
        # 首批：5 箱 × 100 元
        tables = {
            "customers": [{"external_code": "C1", "name": "回补客户",
                           "customer_role": "terminal"}],
            "products": [{"sku": "A", "name": "商品A", "base_category": "乳品",
                          "unit_cost": "50.00"}],
            "sales_orders": [{"doc_no": "S-9", "business_date": "2026-11-02",
                              "customer_name": "回补客户"}],
            "sales_order_lines": [{"doc_no": "S-9", "sku": "A", "trade_unit": "箱",
                                   "trade_qty": "5", "trade_unit_price": "100.00",
                                   "base_unit": "瓶", "base_qty": "60"}],
            "returns": [],
        }
        _import(seed, tables, "aud-bf-1")
        # 回补：单价 100 -> 120
        changed = {**tables, "sales_order_lines": [
            {**tables["sales_order_lines"][0], "trade_unit_price": "120.00"}]}
        pkg = StandardPackage(
            tenant_id=seed.tenant_id, batch_hash="aud-bf-2",
            data_cutoff_at="2026-11-25T00:00:00+08:00", exporter_name="audit",
            tables=changed)
        with seed.session() as s:
            summary = import_package(s, pkg)
            s.commit()
        assert any("S-9" in d for d in summary.backfill_diffs)  # 识别出原单差异
        with seed.session() as s:
            _cover_november(s, seed.tenant_id, "backfill")
            # 标准层不静默改：仍为 500，差异待人核
            assert metrics.net_sales_cents(s, seed.tenant_id,
                                           "2026-11-01", "2026-12-01") == 500_00
            freeze_period(s, seed.tenant_id, "net_sales", "2026-11",
                          "2026-11-01", "2026-12-01", "2026-11-30T23:59:59+08:00")
            s.commit()
        with seed.session() as s:
            # 重复冻结被拒绝
            with pytest.raises(FrozenConflict):
                freeze_period(s, seed.tenant_id, "net_sales", "2026-11",
                              "2026-11-01", "2026-12-01", "2026-11-30T23:59:59+08:00")
            # 补入 500 元退货后重算：披露差异并留痕，冻结值才可刷新
            s.execute(
                text("INSERT INTO std_returns"
                     " (tenant_id, doc_no, business_date, posted_at, customer_id, batch_id)"
                     " SELECT :t, 'R-9', '2026-11-20', now(), customer_id,"
                     "  (SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1)"
                     " FROM std_customers WHERE tenant_id = :t"),
                {"t": seed.tenant_id},
            )
            rid = s.execute(text("SELECT return_id FROM std_returns WHERE tenant_id = :t"),
                            {"t": seed.tenant_id}).scalar()
            pid = s.execute(text("SELECT product_id FROM std_products WHERE tenant_id = :t"),
                            {"t": seed.tenant_id}).scalar()
            s.execute(
                text("INSERT INTO std_return_lines"
                     " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                     "  trade_unit_price_cents, base_unit, base_qty)"
                     " VALUES (:t, :r, :p, '箱', 5, 10000, '瓶', 60)"),
                {"t": seed.tenant_id, "r": rid, "p": pid},
            )
            disc = recalc_and_disclose(s, seed.tenant_id, "net_sales", "2026-11",
                                       "2026-11-01", "2026-12-01")
            assert disc is not None
            assert disc.old_value_cents == 500_00
            assert disc.new_value_cents == 0
            assert disc.changed_doc_refs == ["return:R-9"]
            assert s.scalar(text("SELECT changed_doc_refs FROM metric_recalc_diffs"
                                 " WHERE tenant_id = :t"), {"t": seed.tenant_id}) == ["return:R-9"]
            s.commit()
        with seed.session() as s:
            cnt = s.execute(
                text("SELECT count(*) FROM metric_recalc_diffs WHERE tenant_id = :t"),
                {"t": seed.tenant_id},
            ).scalar()
            assert cnt == 1  # 披露记录存在
            frozen = s.execute(
                text("SELECT value_cents FROM metric_frozen_snapshots"
                     " WHERE tenant_id = :t AND period = '2026-11'"),
                {"t": seed.tenant_id},
            ).scalar()
            assert int(frozen) == 0  # 披露后才允许刷新


