"""模拟已落库的旧舟谱销售行。旧档案进价保留在库，不能当成交易成本。"""

from datetime import date

import pytest
from sqlalchemy import text

from shangmao.api.ai_advisor import build_advisor_draft
from shangmao.api.alert_radar import _detect_price_inversion_and_margin_bleed
from shangmao.api.cockpit_queries import CockpitFilters, query_overview
from shangmao.api.cockpit_queries_l23 import query_finance
from shangmao.auth.viewer import ViewerContext
from shangmao.eval_v2.rolling_backtest import run_erp_rolling_backtest_db
from shangmao.finance.inversion_wave2 import scan_three_level_inversions_db
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.reconcile.metrics import gross_profit_one_cents
from shangmao.reconcile.quality import run_quality_checks
from shangmao.reconcile.safety_floor import evaluate_safety_floor
from shangmao.sandbox_whatif.engine import WhatIfLevers, run_historical_whatif_sandbox

pytestmark = pytest.mark.contract
PERIOD = CockpitFilters("2026-11-01", "2026-12-01", "2026-11-30")
ZHOUPU = "auto_fetch:zhoupu"


def _sale(seed, doc, *, exporter=ZHOUPU, evidence=None, unit_cost="8"):
    # 直接构造升级前的标准行，绕开新版 CSV 解析器，模拟已保存的正成本及旧覆盖声明。
    package = StandardPackage(
        tenant_id=seed.tenant_id, batch_hash=doc, exporter_name=exporter,
        data_cutoff_at="2026-11-30T18:00:00+08:00", source_system="zhoupu",
        tables={
            "customers": [{"name": "合成店", "external_code": "C", "customer_role": "terminal"}],
            "assignments": [{
                "customer_name": "合成店", "rep_user_id": "rep", "valid_from": "2026-01-01",
                "assignment_source": "erp_master",
            }],
            "products": [{"sku": "K", "name": "合成品", "base_category": "测试", "unit_cost": "8"}],
            "sales_orders": [
                {"doc_no": doc, "business_date": "2026-11-10", "customer_name": "合成店"}
            ],
            "sales_order_lines": [{
                "doc_no": doc, "line_no": "1", "sku": "K", "trade_unit": "瓶",
                "trade_qty": "10", "trade_unit_price": "10", "base_unit": "瓶",
                "base_qty": "10", "unit_cost": unit_cost,
            }],
        },
        coverage=[
            {"business_date": "2026-11-10", "domain": d, "status": "complete"}
            for d in ("cost", "returns")
        ],
        extra_raw_docs=[("zhoupu_sales_evidence", evidence)] if evidence is not None else [],
    )
    with seed.session() as s, s.begin():
        return import_package(s, package).batch_id


@pytest.mark.parametrize(("exporter", "evidence", "covered"), [
    (ZHOUPU, None, False),
    (ZHOUPU, {"version": None}, False),
    (ZHOUPU, {"version": "1"}, False),
    (ZHOUPU, {"version": 2}, False),
    (ZHOUPU + ":old", {"version": 1}, False),
    (ZHOUPU, {"version": 1}, True),
    ("auto_fetch:qince", None, True),
    ("zhoupu-erp", None, True),
])
def test_cost_evidence_is_scoped_to_importer_and_batch(seed, as_role, exporter, evidence, covered):
    t = seed.tenant_id
    bid = _sale(seed, "S", exporter=exporter, evidence=evidence)
    with seed.session() as s, s.begin():
        # 另一租户的同批号证据不能使本租户旧批次生效，即使由导入端管理员查询。
        s.execute(text(
            "INSERT INTO raw_documents(tenant_id,batch_id,doc_type,payload)"
            " VALUES (:other,:b,'zhoupu_sales_evidence',jsonb_build_object('version',1))"
        ), {"other": t + "-other", "b": bid})
        assert gross_profit_one_cents(s, t, "2026-11-01", "2026-12-01") == (
            (2000, 0, 0) if covered else (0, 1, 10000)
        )
    with as_role(t, "boss", "boss") as s:
        for query in (query_overview, query_finance):
            kpi = query(s, ViewerContext(t, "boss", "boss", False), PERIOD).data["kpi"]
            assert kpi["net_sales_cents"] == 10000
            assert kpi["gross_profit_one_cents"] == (2000 if covered else None)
            assert kpi["cost_coverage_status"] == ("complete" if covered else "none")
        assert s.scalar(text("SELECT unit_cost_cents FROM std_sales_order_lines")) == 800


def test_return_uses_original_sale_batch_and_mixed_coverage(seed, as_role):
    t = seed.tenant_id
    _sale(seed, "OLD")
    new = _sale(seed, "NEW", evidence={"version": 1}, unit_cost="6")
    with seed.session() as s, s.begin():
        # 历史已挂原销售行的退款。退货批次有凭据，不可连带解锁其旧原单成本。
        s.execute(text("""
            WITH refund AS (
                INSERT INTO std_returns(tenant_id, doc_no, business_date, posted_at,
                                        customer_id, batch_id, source_system)
                SELECT :t, 'R', '2026-11-15', now(), billing_customer_id, :b, 'zhoupu'
                FROM std_sales_orders WHERE tenant_id=:t AND doc_no='OLD'
                RETURNING return_id
            )
            INSERT INTO std_return_lines(tenant_id, return_id, product_id, trade_unit,
                trade_qty, trade_unit_price_cents, base_unit, base_qty,
                source_order_id, source_line_id)
            SELECT :t, refund.return_id, l.product_id, '瓶', 2, 1000, '瓶', 2, o.order_id, l.line_id
            FROM std_sales_orders o JOIN std_sales_order_lines l USING(order_id)
            CROSS JOIN refund WHERE o.tenant_id=:t AND o.doc_no='OLD'
        """), {"t": t, "b": new})
    with as_role(t, "fin", "finance") as s:
        assert gross_profit_one_cents(s, t, "2026-11-15", "2026-12-01") == (0, 1, -2000)
        assert gross_profit_one_cents(s, t, "2026-11-01", "2026-12-01") == (4000, 2, 8000)
        for query in (query_overview, query_finance):
            kpi = query(s, ViewerContext(t, "fin", "finance", False), PERIOD).data["kpi"]
            assert kpi["net_sales_cents"] == 18000
            assert kpi["gross_profit_one_cents"] == 4000
            assert kpi["cost_coverage_status"] == "partial"
            assert kpi["covered_cost_rows"] == 1
            assert kpi["missing_cost_rows"] == 2


def test_legacy_cost_cannot_trigger_inversion_or_confirm_margin(seed, as_role, tmp_path):
    t = seed.tenant_id
    _sale(seed, "OLD", unit_cost="16")
    with as_role(t, "boss", "boss") as s:
        viewer = ViewerContext(t, "boss", "boss", False)
        report = scan_three_level_inversions_db(s, t, period="2026-11")
        assert report.missing_cost_line_count == 1
        assert report.l1_inverted_count == 0
        for limit in (1000, 100000):
            issues = run_quality_checks(s, t, top_sales_limit_cents=limit)
            assert any("成本待核" in issue.detail for issue in issues)
        alerts, _ = _detect_price_inversion_and_margin_bleed(s, viewer, PERIOD)
        assert not alerts
        floor = evaluate_safety_floor(s, t, as_of_date=date(2026, 11, 30))
        assert not any(a.invariant_id.startswith("sf_06") for a in floor.alerts)
        assert any("sf_06" in d and "缺成本" in d for d in floor.disclosures)
        draft, _ = build_advisor_draft(
            s, viewer, PERIOD, message="净销售额是多少？", config_dir=tmp_path,
            allow_llm_polish=False,
        )
        assert "毛利待核" in draft.reply
        assert "已核毛利" not in draft.reply
    with as_role(t, "rep", "sales") as s:
        kpi = query_overview(s, ViewerContext(t, "rep", "sales", False), PERIOD).data["kpi"]
        assert kpi["gross_sales_cents"] == 10000
        assert "gross_profit_one_cents" not in kpi


def test_legacy_gift_and_new_missing_cost_cannot_use_catalog(seed, as_role):
    t = seed.tenant_id
    _sale(seed, "OLD")
    _sale(seed, "NEW", evidence={"version": 1}, unit_cost=None)
    with seed.session() as s, s.begin():
        s.execute(text("""
            INSERT INTO std_sales_order_lines(tenant_id, order_id, product_id, trade_unit,
                trade_qty, trade_unit_price_cents, base_unit, base_qty,
                is_free_gift, unit_cost_cents)
            SELECT :t, o.order_id, l.product_id, '瓶', 1, 0, '瓶', 1, true, 800
            FROM std_sales_orders o JOIN std_sales_order_lines l USING(order_id)
            WHERE o.tenant_id=:t AND o.doc_no='OLD'
        """), {"t": t})
    with as_role(t, "boss", "boss") as s:
        kpi = query_overview(s, ViewerContext(t, "boss", "boss", False), PERIOD).data["kpi"]
        assert kpi["net_sales_cents"] == 20000
        assert kpi["gross_profit_one_cents"] is None
        assert kpi["missing_cost_rows"] == 3
        sandbox = run_historical_whatif_sandbox(s, t, period="2026-11", levers=WhatIfLevers())
        assert sandbox.missing_cost_line_count == 3
        assert not sandbox.computable
        backtest = run_erp_rolling_backtest_db(s, t, data_authenticity="simulated")
        assert backtest.cost_missing_ratio == 1
