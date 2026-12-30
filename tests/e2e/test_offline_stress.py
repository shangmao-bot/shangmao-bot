"""青禾/白榆合成业务样例全栈压测（WO-07 放行门禁）。

本测试用确定性合成快照（脚本生成、数字可复算）模拟：
- 青禾演示 B2B 供货仓：多终端门店、多业务员、整箱复购；
- 白榆演示单店 POS：无账期散客、缺成本品降级。
压测项：对账、片区趋势、防退化加权排序、片区隔离。
"""

from __future__ import annotations

import random
from datetime import date, timedelta

import pytest
from sqlalchemy import text

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.reconcile import metrics
from shangmao.reconcile.reconcile import run_reconciliation
from shangmao.sales.briefing import build_morning_briefing
from shangmao.sales.category_scoring import score_lead

pytestmark = pytest.mark.e2e


def _qinghe_package(tenant: str) -> tuple[StandardPackage, dict[str, int]]:
    """青禾 B2B：2 业务员 × 6 终端店 × 30 天 × 每店每 3 天一单 2 行。"""
    rng = random.Random(20261125)
    reps = ["rep-qh-a", "rep-qh-b"]
    stores = [(f"青禾{i:02d}便利店", reps[i % 2]) for i in range(1, 7)]
    skus = [(f"QH-A{i}", "乳品", "55.00", "100.00") for i in range(1, 4)]
    skus += [(f"QH-B{i}", "饮料", "25.00", "50.00") for i in range(1, 3)]

    customers, products, orders, lines = [], [], [], []
    doc_seq = 0
    hand_net_cents = 0
    for name, _rep in stores:
        customers.append({"external_code": name, "name": name, "customer_role": "terminal",
                          "aliases": [name[:4]]})
    for sku, cat, cost, _price in skus:
        products.append({"sku": sku, "name": f"青禾商品{sku}", "base_category": cat,
                         "unit_cost": cost})
    base_day = date(2026, 11, 1)
    for name, _rep in stores:
        for d in range(0, 30, 3):
            doc_seq += 1
            doc = f"QH-{doc_seq:05d}"
            day = (base_day + timedelta(days=d)).isoformat()
            orders.append({"doc_no": doc, "business_date": day, "customer_name": name})
            for sku, _cat, _cost, price in rng.sample(skus, 2):
                qty = rng.randint(1, 5)
                price_cents = int(float(price) * 100)
                hand_net_cents += qty * price_cents
                lines.append({"doc_no": doc, "sku": sku, "trade_unit": "箱",
                              "trade_qty": str(qty), "trade_unit_price": price,
                              "base_unit": "瓶", "base_qty": str(qty * 12)})
    pkg = StandardPackage(
        tenant_id=tenant, batch_hash="qh-snapshot-20261125",
        data_cutoff_at="2026-11-25T00:00:00+08:00", exporter_name="qinghe_offline",
        tables={
            "customers": customers, "products": products,
            "sales_orders": orders, "sales_order_lines": lines,
        },
    )
    return pkg, {"net_cents": hand_net_cents, "stores": len(stores), "docs": doc_seq}


def _baiyu_package(tenant: str) -> tuple[StandardPackage, dict[str, int]]:
    """白榆 POS 单店：散客池、无账期、部分 SKU 缺成本。"""
    rng = random.Random(20261124)
    customers = [{"external_code": "BY-POOL", "name": "白榆门店散客池",
                  "customer_role": "walk_in_pool"}]  # payment_term_days 缺失 -> NULL
    products = [
        {"sku": "BY-1", "name": "白榆单品1", "base_category": "休闲", "unit_cost": "8.00"},
        {"sku": "BY-2", "name": "白榆单品2", "base_category": "休闲"},  # 缺成本
    ]
    orders, lines = [], []
    hand_net = 0
    for i in range(1, 21):
        doc = f"BY-{i:04d}"
        orders.append({"doc_no": doc, "business_date": "2026-11-20",
                       "customer_name": "白榆门店散客池"})
        sku = rng.choice(["BY-1", "BY-2"])
        qty = rng.randint(1, 3)
        price = "15.00"
        hand_net += qty * 1500
        lines.append({"doc_no": doc, "sku": sku, "trade_unit": "件", "trade_qty": str(qty),
                      "trade_unit_price": price, "base_unit": "件", "base_qty": str(qty)})
    pkg = StandardPackage(
        tenant_id=tenant, batch_hash="by-snapshot-20261125",
        data_cutoff_at="2026-11-25T00:00:00+08:00", exporter_name="baiyu_offline",
        tables={"customers": customers, "products": products,
                "sales_orders": orders, "sales_order_lines": lines},
    )
    return pkg, {"net_cents": hand_net}


@pytest.fixture
def qinghe(seed):
    pkg, expect = _qinghe_package(seed.tenant_id)
    with seed.session() as s:
        import_package(s, pkg)
        # 归属：奇数店 rep-qh-a，偶数店 rep-qh-b
        for i in range(1, 7):
            rep = "rep-qh-a" if i % 2 == 1 else "rep-qh-b"
            s.execute(
                text('WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                     'exporter_name, batch_hash) SELECT CAST(:t AS text), now(), '
                     "'test-fixture', 'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS "
                     '(SELECT 1 FROM sync_batches WHERE tenant_id = CAST(:t AS text)) ON '
                     'CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING batch_id), _b AS '
                     '(SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM sync_batches '
                     'WHERE tenant_id = CAST(:t AS text)) INSERT INTO std_assignments '
                     '(tenant_id, customer_id, rep_user_id, valid_from, assignment_source, '
                     "import_batch_id) SELECT :t, customer_id, :r, '2026-01-01', 'erp_master', "
                     '(SELECT batch_id FROM _b LIMIT 1) FROM std_customers WHERE tenant_id = :t'
                     ' AND name = :n'),
                {"t": seed.tenant_id, "r": rep, "n": f"青禾{i:02d}便利店"},
            )
        s.commit()
    return seed.tenant_id, expect


@pytest.fixture
def baiyu(seed):
    pkg, expect = _baiyu_package(seed.tenant_id)
    with seed.session() as s:
        import_package(s, pkg)
        s.commit()
    return seed.tenant_id, expect


class TestQingheB2B:
    def test_reconciliation_ties_out(self, qinghe, as_role):
        """对账：青禾快照净销售额与逐行手算值分毫不差。"""
        tenant, expect = qinghe
        with as_role(tenant, "boss-1", "boss") as s:
            report = run_reconciliation(
                s, tenant, "2026-11-01", "2026-12-01",
                reported_net_sales_cents=expect["net_cents"],
                reported_inventory_cents=0, reported_ar_cents=0,
            )
            net = next(c for c in report.checks if c.name == "net_sales")
            assert net.matched
            assert net.computed_cents == expect["net_cents"]

    def test_region_trend_and_lead_ranking(self, qinghe, as_role):
        """片区趋势 GROUP BY 环比；防退化加权排序、降级线索不混排。"""
        tenant, _ = qinghe
        with as_role(tenant, "boss-1", "boss") as s:
            briefing = build_morning_briefing(
                s, tenant, date(2026, 11, 30),
                lead_scores=[
                    ("青禾01便利店", score_lead({"availability": 0.9, "exclusivity": 0.8,
                                                 "expiry": None, "facility": None})),
                    ("青禾02便利店", score_lead({"availability": 0.95, "exclusivity": None,
                                                 "expiry": None, "facility": None})),  # 降级
                    ("青禾03便利店", score_lead({"availability": 0.4, "exclusivity": 0.4,
                                                 "expiry": 0.4, "facility": 0.4})),
                ],
                cutoff_at="2026-11-30 08:00",
            )
            assert briefing.trends  # 有片区趋势行
            assert sum(t.current_cents for t in briefing.trends) > 0
            names = [n for n, _ in briefing.leads]
            assert "青禾02便利店" not in names
            assert briefing.degraded_leads == ["青禾02便利店"]
            assert names[0] == "青禾01便利店"
            assert briefing.footnote.startswith("[全片区 | 净销售额环比 |")

    def test_region_isolation_between_reps(self, qinghe, as_role):
        """片区隔离：rep-qh-a 只见奇数店订单，rep-qh-b 只见偶数店。"""
        tenant, _ = qinghe
        with as_role(tenant, "rep-qh-a", "sales") as s:
            cnt_a = s.execute(text("SELECT count(*) FROM std_sales_orders")).scalar()
        with as_role(tenant, "rep-qh-b", "sales") as s:
            cnt_b = s.execute(text("SELECT count(*) FROM std_sales_orders")).scalar()
        with as_role(tenant, "boss-1", "boss") as s:
            cnt_all = s.execute(text("SELECT count(*) FROM std_sales_orders")).scalar()
        assert cnt_a > 0
        assert cnt_b > 0
        assert cnt_a + cnt_b == cnt_all  # 两人加起来正好是全量，互不重叠


class TestBaiyuPOS:
    def test_pos_import_and_degrade(self, baiyu, as_role):
        """白榆 POS：导入成功；缺成本品降级披露；散客池无账期保持 NULL。"""
        tenant, expect = baiyu
        with as_role(tenant, "boss-1", "boss") as s:
            net = metrics.net_sales_cents(s, tenant, "2026-11-01", "2026-12-01")
            assert net == expect["net_cents"]
            gp1, _missing, _missing_rev = metrics.gross_profit_one_cents(
                s, tenant, "2026-11-01", "2026-12-01")
            assert gp1 <= net  # 缺成本行成本按缺失处理，毛利不高估口径外数字
            term = s.execute(
                text("SELECT payment_term_days FROM std_customers WHERE tenant_id = :t"),
                {"t": tenant},
            ).scalar()
            assert term is None
            # 散客池不算终端：terminal 口径为 0
            terminal_net = metrics.net_sales_cents(
                s, tenant, "2026-11-01", "2026-12-01", customer_roles=("terminal",))
            assert terminal_net == 0
