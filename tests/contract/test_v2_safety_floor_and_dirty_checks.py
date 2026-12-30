"""V2-WO-01 Part B 契约测试：六项资金安全带 + 8 类主数据高频脏点。

覆盖：按结算主体的小额多门店累计授信击穿、缺账期绝不报平安、残次仓不混入
临期预警、缺成本不推算亏损额、RLS 不串租户、业务员只见自己片区、
8 类脏点注入检出率、干净快照零误报、探针向后兼容。
全部使用合成样例（门店甲 / 门店乙 / SKU-001 / 主仓 / 残次仓）。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from probes.probe_erp_sample import dry_run_report, probe_snapshot_dirty_checks
from sqlalchemy import text

from shangmao.reconcile.master_dirty_checks import (
    MASTER_DIRTY_CHECKS,
    DirtySeverity,
    scan_master_dirty_db,
    scan_master_dirty_snapshot,
)
from shangmao.reconcile.safety_floor import evaluate_safety_floor

pytestmark = pytest.mark.contract

AS_OF = date(2026, 11, 20)
ALL_DIRTY_CHECK_IDS = {check[0] for check in MASTER_DIRTY_CHECKS}


def _batch(s: Any, t: str) -> int:
    s.execute(
        text(
            "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
            " VALUES (:t, now(), 'seed', :h)"
        ),
        {"t": t, "h": f"wo01b-{t}"},
    )
    return s.execute(
        text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"), {"t": t}
    ).scalar_one()


def _cust(
    s: Any,
    t: str,
    name: str,
    *,
    role: str = "terminal",
    term: int | None = None,
    billing: int | None = None,
    store_id: str | None = None,
) -> int:
    return s.execute(
        text(
            "INSERT INTO std_customers"
            " (tenant_id, name, customer_role, payment_term_days, billing_customer_id,"
            "  platform_store_id)"
            " VALUES (:t, :n, :r, :term, :b, :ps) RETURNING customer_id"
        ),
        {"t": t, "n": name, "r": role, "term": term, "b": billing, "ps": store_id},
    ).scalar_one()


def _prod(s: Any, t: str, sku: str, name: str, *, cost: int | None = None) -> int:
    return s.execute(
        text(
            "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
            " VALUES (:t, :sku, :n, '乳品', :c) RETURNING product_id"
        ),
        {"t": t, "sku": sku, "n": name, "c": cost},
    ).scalar_one()


def _wh(s: Any, t: str, name: str, wtype: str, sellable: bool) -> int:
    return s.execute(
        text(
            "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
            " VALUES (:t, :n, :w, :s) RETURNING warehouse_id"
        ),
        {"t": t, "n": name, "w": wtype, "s": sellable},
    ).scalar_one()


def _order(
    s: Any,
    t: str,
    batch: int,
    doc_no: str,
    biz: str,
    billing: int,
    *,
    delivery: int | None = None,
    is_reversal: bool = False,
    original: int | None = None,
) -> int:
    return s.execute(
        text(
            "INSERT INTO std_sales_orders"
            " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
            "  delivery_store_id, is_reversal, original_doc_id, batch_id)"
            " VALUES (:t, :dn, :biz, now(), :b, :d, :rev, :orig, :batch)"
            " RETURNING order_id"
        ),
        {
            "t": t,
            "dn": doc_no,
            "biz": biz,
            "b": billing,
            "d": delivery,
            "rev": is_reversal,
            "orig": original,
            "batch": batch,
        },
    ).scalar_one()


def _line(
    s: Any,
    t: str,
    order: int,
    product: int,
    qty: float,
    price: int,
    *,
    cost: int | None = None,
    gift: bool = False,
    promo: int | None = None,
    base_qty: float = 12,
) -> int:
    return s.execute(
        text(
            "INSERT INTO std_sales_order_lines"
            " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
            "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents,"
            "  is_free_gift, gift_promo_id)"
            " VALUES (:t, :o, :p, '箱', :q, :price, '瓶', :bq, :c, :gift, :promo)"
            " RETURNING line_id"
        ),
        {
            "t": t,
            "o": order,
            "p": product,
            "q": qty,
            "price": price,
            "bq": base_qty,
            "c": cost,
            "gift": gift,
            "promo": promo,
        },
    ).scalar_one()


def _ar(s: Any, t: str, customer: int, balance: int, snap: str = "2026-11-20") -> None:
    s.execute(
        text(
            "INSERT INTO std_ar_snapshots (tenant_id, snapshot_date, customer_id, balance_cents)"
            " VALUES (:t, :d, :c, :b)"
        ),
        {"t": t, "d": snap, "c": customer, "b": balance},
    )


def _payment(s: Any, t: str, batch: int, doc_no: str, biz: str, customer: int, amount: int) -> int:
    return s.execute(
        text(
            "INSERT INTO std_payments"
            " (tenant_id, doc_no, business_date, posted_at, customer_id, amount_cents, batch_id)"
            " VALUES (:t, :dn, :biz, now(), :c, :a, :batch) RETURNING payment_id"
        ),
        {"t": t, "dn": doc_no, "biz": biz, "c": customer, "a": amount, "batch": batch},
    ).scalar_one()


def _alloc(s: Any, t: str, payment: int, order: int, amount: int) -> None:
    s.execute(
        text(
            "INSERT INTO std_payment_allocations (tenant_id, payment_id, order_id, amount_cents)"
            " VALUES (:t, :p, :o, :a)"
        ),
        {"t": t, "p": payment, "o": order, "a": amount},
    )


def _ret(
    s: Any,
    t: str,
    batch: int,
    doc_no: str,
    biz: str,
    customer: int,
    *,
    amount: int | None = None,
    is_reversal: bool = False,
    original: int | None = None,
) -> int:
    return s.execute(
        text(
            "INSERT INTO std_returns"
            " (tenant_id, doc_no, business_date, posted_at, customer_id,"
            "  header_return_amount_cents, is_reversal, original_doc_id, batch_id)"
            " VALUES (:t, :dn, :biz, now(), :c, :amt, :rev, :orig, :batch)"
            " RETURNING return_id"
        ),
        {
            "t": t,
            "dn": doc_no,
            "biz": biz,
            "c": customer,
            "amt": amount,
            "rev": is_reversal,
            "orig": original,
            "batch": batch,
        },
    ).scalar_one()


def _inv(
    s: Any, t: str, wh: int, product: int, on_hand: float, expiry: str | None = None
) -> None:
    s.execute(
        text(
            "INSERT INTO std_inventory_snapshots"
            " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, expiry_date)"
            " VALUES (:t, '2026-11-20', :w, :p, :q, :e)"
        ),
        {"t": t, "w": wh, "p": product, "q": on_hand, "e": expiry},
    )


def _policy(s: Any, t: str, name: str, vfrom: str, vto: str) -> int:
    return s.execute(
        text(
            "INSERT INTO std_policies (tenant_id, name, valid_from, valid_to)"
            " VALUES (:t, :n, :f, :v) RETURNING policy_id"
        ),
        {"t": t, "n": name, "f": vfrom, "v": vto},
    ).scalar_one()


def _assign(
    s: Any, t: str, customer: int, rep: str, vfrom: str, vto: str | None = None
) -> None:
    s.execute(
        text(
            'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, '
            "batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', 'test-assign-' || "
            'CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM sync_batches WHERE tenant_id = '
            'CAST(:t AS text)) ON CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING '
            'batch_id), _b AS (SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM '
            'sync_batches WHERE tenant_id = CAST(:t AS text)) INSERT INTO std_assignments '
            '(tenant_id, customer_id, rep_user_id, valid_from, valid_to, assignment_source, '
            "import_batch_id) VALUES (:t, :c, :r, :f, :v, 'erp_master', (SELECT batch_id FROM "
            '_b LIMIT 1))'
        ),
        {"t": t, "c": customer, "r": rep, "f": vfrom, "v": vto},
    )


def _pack(
    s: Any,
    t: str,
    pack_key: str,
    sku: str,
    *,
    gtin: str | None = None,
    vfrom: str = "2026-01-01",
    status: str = "confirmed",
) -> None:
    s.execute(
        text(
            "INSERT INTO ont_product_packs"
            " (tenant_id, pack_key, canonical_sku, unit_name, base_unit, units_per_trade,"
            "  gtin, valid_from, status)"
            " VALUES (:t, :k, :sku, '箱', '瓶', 12, :gtin, :f, :st)"
        ),
        {"t": t, "k": pack_key, "sku": sku, "gtin": gtin, "f": vfrom, "st": status},
    )


def _seed_safety_floor_world(seed: Any) -> dict[str, Any]:
    """一个能同时命中 6 项安全带的合成世界（含残次仓、缺账期、缺成本样例）。"""
    t = seed.tenant_id
    with seed.session() as s:
        batch = _batch(s, t)
        hq = _cust(s, t, "总部结算甲", role="chain_hq", term=15)
        store_a = _cust(s, t, "门店甲", billing=hq)
        store_b = _cust(s, t, "门店乙", billing=hq)
        lone_c = _cust(s, t, "独立店丙", term=None)
        p1 = _prod(s, t, "SKU-001", "经典牛奶", cost=200)
        p2 = _prod(s, t, "SKU-002", "苏打汽水", cost=100)
        p3 = _prod(s, t, "SKU-003", "无成本商品", cost=None)
        main_wh = _wh(s, t, "主仓", "main", True)
        _wh(s, t, "残次仓", "damaged", False)
        _assign(s, t, store_a, "rep-a", "2026-01-01")
        _assign(s, t, store_b, "rep-b", "2026-01-01")
        _assign(s, t, lone_c, "rep-c", "2026-01-01")

        so_a1 = _order(s, t, batch, "SO-A1", "2026-10-05", hq, delivery=store_a)
        _line(s, t, so_a1, p1, 10, 100, cost=200)
        so_a2 = _order(s, t, batch, "SO-A2", "2026-10-08", hq, delivery=store_b)
        _line(s, t, so_a2, p2, 2, 5000, cost=100)
        so_rev_orig = _order(s, t, batch, "SO-A1-ORIG", "2026-10-04", hq, delivery=store_a)
        _line(s, t, so_rev_orig, p1, 10, 100, cost=200)
        so_r1 = _order(
            s, t, batch, "SO-R1", "2026-11-18", hq, delivery=store_a,
            is_reversal=True, original=so_rev_orig,
        )
        _line(s, t, so_r1, p1, 10, 100, cost=200)
        _order(
            s, t, batch, "SO-R2", "2026-11-19", hq, delivery=store_b, is_reversal=True
        )
        policy_old = _policy(s, t, "过期促销", "2026-09-01", "2026-10-31")
        _policy(s, t, "生效促销", "2026-11-01", "2026-12-31")
        so_g1 = _order(s, t, batch, "SO-G1", "2026-11-18", hq, delivery=store_a)
        _line(s, t, so_g1, p1, 2, 500, gift=True, promo=policy_old)
        so_c1 = _order(s, t, batch, "SO-C1", "2026-11-15", hq, delivery=store_a)
        _line(s, t, so_c1, p3, 1, 300, cost=None)

        _ret(s, t, batch, "RT-1", "2026-11-12", store_a, amount=300_000)
        _ret(s, t, batch, "RT-2", "2026-11-13", store_b, is_reversal=True)

        pay1 = _payment(s, t, batch, "PAY-1", "2026-11-15", store_a, 120_000)
        _alloc(s, t, pay1, so_a1, 100_000)
        pay2 = _payment(s, t, batch, "PAY-2", "2026-11-16", store_b, 100_000)
        _alloc(s, t, pay2, so_a2, 100_000)

        _ar(s, t, store_a, 300_000)
        _ar(s, t, store_b, 300_000)
        _ar(s, t, lone_c, 50_000)

        _inv(s, t, main_wh, p1, -80)
        _inv(s, t, main_wh, p2, 50, expiry="2026-11-28")
        _inv(s, t, main_wh, p3, 30, expiry=None)
        s.commit()
    return {"hq": hq, "store_a": store_a, "store_b": store_b, "lone_c": lone_c}


class TestSafetyFloor:
    def test_all_six_invariants_fire_with_expected_evidence(self, seed, as_role):
        world = _seed_safety_floor_world(seed)
        t = seed.tenant_id
        with as_role(t, "finance-1", "finance") as s:
            report = evaluate_safety_floor(s, t, as_of_date=AS_OF)
        alerts = report.alerts
        assert report.cannot_be_disabled is True
        assert report.as_of_date == AS_OF
        assert {a.invariant_id for a in alerts} == {
            "sf_01_ar_overdue_or_credit_breach",
            "sf_02_payment_vs_ar_gap",
            "sf_03_large_negative_stock",
            "sf_04_large_return_or_reversal",
            "sf_05_expired_policy_in_use",
            "sf_06_verified_cost_inversion_and_near_expiry",
        }

        sf01 = [a for a in alerts if a.invariant_id == "sf_01_ar_overdue_or_credit_breach"]
        credit = [a for a in sf01 if (a.amount_cents or 0) >= 500_000]
        assert credit, "小额多门店累计超授信线必须触发"
        assert credit[0].billing_customer_id == world["hq"]
        assert credit[0].amount_cents == 600_000
        overdue = [a for a in sf01 if "SO-A1" in a.evidence_docs]
        assert overdue
        assert "SO-A2" in overdue[0].evidence_docs
        missing_term = [a for a in sf01 if a.missing_data_disclosure]
        assert missing_term, "缺账期绝不报平安"
        assert missing_term[0].missing_data_disclosure == "缺合同账期，待核账期"
        assert missing_term[0].billing_customer_id == world["lone_c"]
        assert missing_term[0].amount_cents == 50_000

        sf02 = [a for a in alerts if a.invariant_id == "sf_02_payment_vs_ar_gap"]
        assert sf02
        assert sf02[0].amount_cents == 20_000
        assert "PAY-1" in sf02[0].evidence_docs
        assert "SO-A1" in sf02[0].evidence_docs

        sf03 = [a for a in alerts if a.invariant_id == "sf_03_large_negative_stock"]
        assert sf03
        assert "主仓" in sf03[0].detail
        assert "SKU-001" in sf03[0].detail
        assert sf03[0].missing_data_disclosure == "账面未盘点"

        sf04 = [a for a in alerts if a.invariant_id == "sf_04_large_return_or_reversal"]
        large = [a for a in sf04 if a.amount_cents == 300_000]
        assert large
        assert "RT-1" in large[0].evidence_docs
        cross_month = [a for a in sf04 if "跨月" in a.detail]
        assert cross_month
        assert "SO-R1" in cross_month[0].evidence_docs
        assert any(d for d in report.disclosures if "SO-R2" in d and "original_doc_id" in d)

        sf05 = [a for a in alerts if a.invariant_id == "sf_05_expired_policy_in_use"]
        assert sf05
        assert "SO-G1" in sf05[0].evidence_docs

        sf06 = [
            a for a in alerts if a.invariant_id == "sf_06_verified_cost_inversion_and_near_expiry"
        ]
        inv = [a for a in sf06 if "倒挂" in a.detail]
        # 行成本 base_qty(12) × 200 − 行收入 trade_qty(10) × 100 = 1400 分
        assert inv
        assert inv[0].amount_cents == 1400
        near = [a for a in sf06 if "临期" in a.detail]
        assert near
        assert any("主仓" in a.detail and "SKU-002" in a.detail for a in near)
        assert all("残次仓" not in a.detail for a in near), "残次仓不得混入临期预警"
        assert any("SKU-003" in d and "缺成本" in d for d in report.disclosures)
        assert any("缺效期" in d for d in report.disclosures)

    def test_rls_no_cross_tenant_leak(self, seed, as_role):
        _seed_safety_floor_world(seed)
        t = seed.tenant_id
        other = seed.__class__(seed.engine)
        with other.session() as s:
            batch = _batch(s, other.tenant_id)
            store = _cust(s, other.tenant_id, "门店甲", term=5)
            _assign(s, other.tenant_id, store, "rep-x", "2026-01-01")
            so = _order(s, other.tenant_id, batch, "SO-B1", "2026-01-10", store)
            p = _prod(s, other.tenant_id, "SKU-001", "经典牛奶", cost=200)
            _line(s, other.tenant_id, so, p, 5, 100, cost=200)
            _ar(s, other.tenant_id, store, 900_000)
            _ret(s, other.tenant_id, batch, "RT-B1", "2026-11-01", store, amount=900_000)
            s.commit()

        with as_role(t, "finance-1", "finance") as s:
            report = evaluate_safety_floor(s, t, as_of_date=AS_OF)
        all_docs = [doc for a in report.alerts for doc in a.evidence_docs]
        assert all("SO-B1" not in doc and "RT-B1" not in doc for doc in all_docs)
        assert all(a.billing_customer_id != store for a in report.alerts)
        assert all((a.amount_cents or 0) != 900_000 for a in report.alerts)
        assert {a.invariant_id for a in report.alerts} <= {
            "sf_01_ar_overdue_or_credit_breach",
            "sf_02_payment_vs_ar_gap",
            "sf_03_large_negative_stock",
            "sf_04_large_return_or_reversal",
            "sf_05_expired_policy_in_use",
            "sf_06_verified_cost_inversion_and_near_expiry",
        }

    def test_sales_role_only_sees_own_patch_and_discloses_inaccessible(self, seed, as_role):
        _seed_safety_floor_world(seed)
        t = seed.tenant_id
        with as_role(t, "rep-a", "sales") as s:
            report = evaluate_safety_floor(s, t, as_of_date=AS_OF)
        forbidden = {"SO-A2", "SO-R2", "RT-2", "PAY-2"}
        for alert in report.alerts:
            assert not (set(alert.evidence_docs) & forbidden), "不得看到同事片区单据"
            assert alert.detail is not None
        sf01 = [
            a for a in report.alerts if a.invariant_id == "sf_01_ar_overdue_or_credit_breach"
        ]
        overdue = [a for a in sf01 if a.evidence_docs]
        assert overdue
        assert overdue[0].evidence_docs == ["SO-A1"]
        assert any("sf_06" in d and "无法核验" in d for d in report.disclosures)
        assert any("盘点记录权限不可见" in (a.missing_data_disclosure or "") for a in report.alerts)


def _seed_dirty_world(seed: Any) -> None:
    """注入全部 8 类主数据脏点（每类至少一处）。"""
    t = seed.tenant_id
    with seed.session() as s:
        batch = _batch(s, t)
        c_clean1 = _cust(s, t, "门店甲", term=15, store_id="PS-A")
        c_clean2 = _cust(s, t, "门店乙", term=30, store_id="PS-B")
        c_orphan = _cust(s, t, "遗留店丙", term=20)
        _cust(s, t, "门店丁A", term=10, store_id="PS-D")
        _cust(s, t, "门店丁B", term=10, store_id="PS-D")
        c_no_term = _cust(s, t, "无账期店戊", term=None)
        p1 = _prod(s, t, "SKU-001", "经典牛奶")
        p2 = _prod(s, t, "SKU-002", "苏打汽水")
        p3 = _prod(s, t, "SKU-003", "无换算商品")
        _prod(s, t, "SKU-004", "商品甲500毫升")
        _prod(s, t, "SKU-005", "商品甲1.5升")
        _pack(s, t, "PK-1", "SKU-001", gtin="6900000000011")
        _pack(s, t, "PK-2", "SKU-004", gtin="6900000000099", vfrom="2026-01-01")
        _pack(s, t, "PK-3", "SKU-005", gtin="6900000000099", vfrom="2026-02-01")
        _assign(s, t, c_clean1, "rep-甲", "2026-01-01")
        _assign(s, t, c_clean2, "rep-甲", "2026-01-01")
        _assign(s, t, c_orphan, "rep-离职", "2026-01-01", "2026-10-31")
        _assign(s, t, c_no_term, "rep-甲", "2026-01-01")
        for cid in (c_clean1, c_clean2, c_no_term):
            _assign(s, t, cid, "rep-乙", "2026-01-01")

        so1 = _order(s, t, batch, "SO-1", "2026-11-15", c_clean1)
        _line(s, t, so1, p1, 2, 2000, base_qty=24)
        so2 = _order(s, t, batch, "SO-2", "2026-11-17", c_clean2)
        _line(s, t, so2, p2, 1, 1000)
        _line(s, t, so2, p2, 1, 5000)
        so3 = _order(s, t, batch, "SO-3", "2026-11-18", c_no_term)
        _line(s, t, so3, p3, 1, 3000, base_qty=12)
        so4 = _order(s, t, batch, "SO-4", "2026-11-10", c_orphan)
        _line(s, t, so4, p1, 1, 2000, base_qty=12)
        policy_old = _policy(s, t, "过期政策", "2026-09-01", "2026-10-31")
        so5 = _order(s, t, batch, "SO-5", "2026-11-19", c_clean1)
        _line(s, t, so5, p1, 1, 100, gift=True, promo=policy_old)
        _ar(s, t, c_orphan, 80_000)
        s.commit()


def _dirty_snapshot() -> dict[str, list[dict[str, Any]]]:
    return {
        "customers": [
            {"customer_id": 1, "name": "门店甲", "customer_role": "terminal",
             "payment_term_days": 15, "platform_store_id": "PS-A"},
            {"customer_id": 2, "name": "门店乙", "customer_role": "terminal",
             "payment_term_days": 30, "platform_store_id": "PS-B"},
            {"customer_id": 3, "name": "遗留店丙", "customer_role": "terminal",
             "payment_term_days": 20},
            {"customer_id": 4, "name": "门店丁A", "customer_role": "terminal",
             "payment_term_days": 10, "platform_store_id": "PS-D"},
            {"customer_id": 5, "name": "门店丁B", "customer_role": "terminal",
             "payment_term_days": 10, "platform_store_id": "PS-D"},
            {"customer_id": 6, "name": "无账期店戊", "customer_role": "terminal"},
        ],
        "products": [
            {"product_id": 1, "sku": "SKU-001", "name": "经典牛奶"},
            {"product_id": 2, "sku": "SKU-002", "name": "苏打汽水"},
            {"product_id": 3, "sku": "SKU-003", "name": "无换算商品"},
            {"product_id": 4, "sku": "SKU-004", "name": "商品甲500毫升"},
            {"product_id": 5, "sku": "SKU-005", "name": "商品甲1.5升"},
        ],
        "packs": [
            {"pack_key": "PK-1", "canonical_sku": "SKU-001", "unit_name": "箱",
             "base_unit": "瓶", "units_per_trade": 12, "gtin": "6900000000011",
             "status": "confirmed", "valid_from": "2026-01-01", "valid_to": None},
            {"pack_key": "PK-2", "canonical_sku": "SKU-004", "unit_name": "箱",
             "base_unit": "瓶", "units_per_trade": 12, "gtin": "6900000000099",
             "status": "confirmed", "valid_from": "2026-01-01", "valid_to": None},
            {"pack_key": "PK-3", "canonical_sku": "SKU-005", "unit_name": "箱",
             "base_unit": "瓶", "units_per_trade": 12, "gtin": "6900000000099",
             "status": "confirmed", "valid_from": "2026-02-01", "valid_to": None},
        ],
        "sales_orders": [
            {"order_id": 1, "doc_no": "SO-1", "business_date": "2026-11-15",
             "billing_customer_id": 1, "is_reversal": False},
            {"order_id": 2, "doc_no": "SO-2", "business_date": "2026-11-17",
             "billing_customer_id": 2, "is_reversal": False},
            {"order_id": 3, "doc_no": "SO-3", "business_date": "2026-11-18",
             "billing_customer_id": 6, "is_reversal": False},
            {"order_id": 4, "doc_no": "SO-4", "business_date": "2026-11-10",
             "billing_customer_id": 3, "is_reversal": False},
            {"order_id": 5, "doc_no": "SO-5", "business_date": "2026-11-19",
             "billing_customer_id": 1, "is_reversal": False},
        ],
        "sales_order_lines": [
            {"order_id": 1, "product_id": 1, "trade_unit": "箱", "trade_qty": 2,
             "trade_unit_price_cents": 2000, "base_unit": "瓶", "base_qty": 24,
             "is_free_gift": False, "gift_promo_id": None},
            {"order_id": 2, "product_id": 2, "trade_unit": "箱", "trade_qty": 1,
             "trade_unit_price_cents": 1000, "base_unit": "瓶", "base_qty": 12,
             "is_free_gift": False, "gift_promo_id": None},
            {"order_id": 2, "product_id": 2, "trade_unit": "箱", "trade_qty": 1,
             "trade_unit_price_cents": 5000, "base_unit": "瓶", "base_qty": 12,
             "is_free_gift": False, "gift_promo_id": None},
            {"order_id": 3, "product_id": 3, "trade_unit": "箱", "trade_qty": 1,
             "trade_unit_price_cents": 3000, "base_unit": "瓶", "base_qty": None,
             "is_free_gift": False, "gift_promo_id": None},
            {"order_id": 4, "product_id": 1, "trade_unit": "箱", "trade_qty": 1,
             "trade_unit_price_cents": 2000, "base_unit": "瓶", "base_qty": 12,
             "is_free_gift": False, "gift_promo_id": None},
            {"order_id": 5, "product_id": 1, "trade_unit": "箱", "trade_qty": 1,
             "trade_unit_price_cents": 100, "base_unit": "瓶", "base_qty": 12,
             "is_free_gift": True, "gift_promo_id": 99},
        ],
        "assignments": [
            {"customer_id": 1, "rep_user_id": "rep-甲", "valid_from": "2026-01-01",
             "valid_to": None},
            {"customer_id": 2, "rep_user_id": "rep-甲", "valid_from": "2026-01-01",
             "valid_to": None},
            {"customer_id": 3, "rep_user_id": "rep-离职", "valid_from": "2026-01-01",
             "valid_to": "2026-10-31"},
            {"customer_id": 4, "rep_user_id": "rep-乙", "valid_from": "2026-01-01",
             "valid_to": None},
            {"customer_id": 5, "rep_user_id": "rep-乙", "valid_from": "2026-01-01",
             "valid_to": None},
            {"customer_id": 6, "rep_user_id": "rep-甲", "valid_from": "2026-01-01",
             "valid_to": None},
        ],
        "policies": [
            {"policy_id": 99, "name": "过期政策", "valid_from": "2026-09-01",
             "valid_to": "2026-10-31"},
        ],
        "ar_snapshots": [
            {"customer_id": 3, "balance_cents": 80_000},
        ],
    }


def _clean_snapshot() -> dict[str, list[dict[str, Any]]]:
    return {
        "customers": [
            {"customer_id": 1, "name": "门店甲", "customer_role": "terminal",
             "payment_term_days": 15, "platform_store_id": "PS-A"},
            {"customer_id": 2, "name": "门店乙", "customer_role": "terminal",
             "payment_term_days": 30, "platform_store_id": "PS-B"},
        ],
        "products": [
            {"product_id": 1, "sku": "SKU-001", "name": "经典牛奶"},
            {"product_id": 2, "sku": "SKU-002", "name": "苏打汽水"},
        ],
        "packs": [
            {"pack_key": "PK-1", "canonical_sku": "SKU-001", "unit_name": "箱",
             "base_unit": "瓶", "units_per_trade": 12, "gtin": "6900000000011",
             "status": "confirmed", "valid_from": "2026-01-01", "valid_to": None},
            {"pack_key": "PK-2", "canonical_sku": "SKU-002", "unit_name": "箱",
             "base_unit": "瓶", "units_per_trade": 12, "gtin": "6900000000022",
             "status": "confirmed", "valid_from": "2026-01-01", "valid_to": None},
        ],
        "sales_orders": [
            {"order_id": 1, "doc_no": "SO-1", "business_date": "2026-11-15",
             "billing_customer_id": 1, "is_reversal": False},
            {"order_id": 2, "doc_no": "SO-2", "business_date": "2026-11-17",
             "billing_customer_id": 2, "is_reversal": False},
        ],
        "sales_order_lines": [
            {"order_id": 1, "product_id": 1, "trade_unit": "箱", "trade_qty": 2,
             "trade_unit_price_cents": 2000, "base_unit": "瓶", "base_qty": 24,
             "is_free_gift": False, "gift_promo_id": None},
            {"order_id": 2, "product_id": 2, "trade_unit": "箱", "trade_qty": 1,
             "trade_unit_price_cents": 3000, "base_unit": "瓶", "base_qty": 12,
             "is_free_gift": False, "gift_promo_id": None},
        ],
        "assignments": [
            {"customer_id": 1, "rep_user_id": "rep-甲", "valid_from": "2026-01-01",
             "valid_to": None},
            {"customer_id": 2, "rep_user_id": "rep-甲", "valid_from": "2026-01-01",
             "valid_to": None},
        ],
        "policies": [],
        "ar_snapshots": [],
    }


def _assert_dirty_world(report: Any) -> None:
    detected = {f.check_id for f in report.findings}
    recall = len(detected & ALL_DIRTY_CHECK_IDS) / len(ALL_DIRTY_CHECK_IDS)
    missing = ALL_DIRTY_CHECK_IDS - detected
    assert recall >= 0.95, f"8 类脏点检出率 {recall} 低于 0.95，缺失：{missing}"
    md05 = [f for f in report.findings if f.check_id == "md_05_terminated_rep_orphan_customer"]
    assert md05
    assert md05[0].severity is DirtySeverity.BLOCKING
    assert report.blocking_count >= 1
    assert report.todo_ranked[0].check_id == "md_05_terminated_rep_orphan_customer"
    assert report.todo_ranked[0].severity is DirtySeverity.BLOCKING
    assert "遗留店丙" in report.todo_ranked[0].detail
    md06 = [f for f in report.findings if f.check_id == "md_06_duplicate_customer_candidate"]
    assert any("PS-D" in f.entity_key for f in md06)
    severities = {f.check_id: f.severity for f in report.findings}
    assert severities["md_01_pack_conversion_missing"] is DirtySeverity.HIGH
    assert severities["md_02_multi_sku_single_barcode"] is DirtySeverity.HIGH
    assert severities["md_03_unit_price_3x_mismatch"] is DirtySeverity.HIGH
    assert severities["md_04_spec_family_unmerged"] is DirtySeverity.MEDIUM
    assert severities["md_07_missing_payment_term_or_role"] is DirtySeverity.MEDIUM
    assert severities["md_08_expired_policy_still_transacting"] is DirtySeverity.HIGH


class TestMasterDirtyChecks:
    def test_db_scan_detects_all_eight_dirty_points(self, seed, as_role):
        _seed_dirty_world(seed)
        t = seed.tenant_id
        with as_role(t, "ops-1", "ops") as s:
            report = scan_master_dirty_db(s, t, as_of_date=AS_OF)
        _assert_dirty_world(report)

    def test_snapshot_scan_detects_all_eight_dirty_points(self):
        report = scan_master_dirty_snapshot(_dirty_snapshot(), as_of_date=AS_OF)
        _assert_dirty_world(report)

    def test_db_and_snapshot_agree_on_check_ids(self, seed, as_role):
        _seed_dirty_world(seed)
        t = seed.tenant_id
        with as_role(t, "ops-1", "ops") as s:
            db_report = scan_master_dirty_db(s, t, as_of_date=AS_OF)
        snap_report = scan_master_dirty_snapshot(_dirty_snapshot(), as_of_date=AS_OF)
        assert {f.check_id for f in db_report.findings} == {
            f.check_id for f in snap_report.findings
        }

    def test_clean_snapshot_has_zero_false_positives(self):
        report = scan_master_dirty_snapshot(_clean_snapshot(), as_of_date=AS_OF)
        assert len(report.findings) == 0, f"干净主数据误报：{report.findings}"
        assert report.blocking_count == 0
        assert report.todo_ranked == []

    def test_todo_ranked_orders_by_severity_then_amount(self):
        report = scan_master_dirty_snapshot(_dirty_snapshot(), as_of_date=AS_OF)
        keys = [
            (
                {"blocking": 0, "high": 1, "medium": 2}[f.severity.value],
                -f.affected_amount_cents,
            )
            for f in report.todo_ranked
        ]
        assert keys == sorted(keys)
        assert len(report.todo_ranked) == len(report.findings)

    def test_dirty_scan_respects_rls_sales_scope(self, seed, as_role):
        _seed_dirty_world(seed)
        t = seed.tenant_id
        with as_role(t, "rep-甲", "sales") as s:
            report = scan_master_dirty_db(s, t, as_of_date=AS_OF)
        detected = {f.check_id for f in report.findings}
        assert "md_05_terminated_rep_orphan_customer" not in detected, (
            "遗留店丙的订单与应收对业务员不可见（RLS），不得越权检出"
        )
        detail_text = " ".join(f.detail for f in report.findings)
        assert "遗留店丙" not in detail_text
        assert {"md_01_pack_conversion_missing", "md_03_unit_price_3x_mismatch",
                "md_07_missing_payment_term_or_role", "md_08_expired_policy_still_transacting",
                } <= detected, "自己片区的脏点必须可见"


class TestProbeBackwardCompat:
    def test_dry_run_report_kept_old_fields(self):
        report = dry_run_report()
        assert report["probe"] == "erp_sample"
        assert report["mode"] == "dry-run"
        assert report["touched_production"] is False
        assert report["verdict"]
        assert report["required_fields"]["customers"] == ["name", "customer_role"]
        assert len(report["checklist"]) == 13
        assert any("md_05" in item for item in report["checklist"])
        assert any("md_08" in item for item in report["checklist"])

    def test_probe_snapshot_dirty_checks_structured_output(self):
        result = probe_snapshot_dirty_checks(_dirty_snapshot(), as_of_date=AS_OF)
        assert result["probe"] == "erp_sample_dirty_checks"
        assert result["check_ids"] == [check[0] for check in MASTER_DIRTY_CHECKS]
        assert result["blocking_count"] >= 1
        assert result["finding_count"] == len(result["findings"])
        assert result["todo_ranked"][0]["check_id"] == "md_05_terminated_rep_orphan_customer"
        assert result["todo_ranked"][0]["severity"] == "blocking"
        assert result["verdict"]
        serialized_ids = {f["check_id"] for f in result["findings"]}
        assert serialized_ids == ALL_DIRTY_CHECK_IDS

    def test_probe_snapshot_dirty_checks_clean_input(self):
        result = probe_snapshot_dirty_checks(_clean_snapshot(), as_of_date=AS_OF)
        assert result["blocking_count"] == 0
        assert result["findings"] == []
        assert result["todo_ranked"] == []
        assert result["disclosures"] == []


class TestOpusPartBAuditRegressions:
    """锁死 Claude Opus 对 V2-WO-01 Part B 审计提出的全部 P0/P1 PoC。"""

    def test_safety_floor_hard_bounds_cannot_be_disabled_by_extreme_params(self, seed, as_role):
        t = seed.tenant_id
        with as_role(t, "finance-1", "finance") as s:
            with pytest.raises(ValueError, match="硬底线"):
                evaluate_safety_floor(s, t, as_of_date=AS_OF, credit_limit_cents=10**15)
            with pytest.raises(ValueError, match="硬底线"):
                evaluate_safety_floor(s, t, as_of_date=AS_OF, near_expiry_days=-30)
            with pytest.raises(ValueError, match="tenant_id"):
                evaluate_safety_floor(s, "", as_of_date=AS_OF)

    def test_empty_tenant_never_reports_all_clear(self, seed, as_role):
        t = seed.tenant_id
        with as_role(t, "finance-1", "finance") as s:
            rep = evaluate_safety_floor(s, t, as_of_date=AS_OF)
            assert any("不视为平安" in d for d in rep.disclosures)
            drep = scan_master_dirty_db(s, t, as_of_date=AS_OF)
            assert any("不视为无脏点" in d for d in drep.disclosures)

    def test_sf04_missing_return_amount_disclosed_and_sf06_multi_batch_preserved(
        self, seed, as_role
    ):
        t = seed.tenant_id
        with seed.session() as s:
            batch = _batch(s, t)
            c1 = _cust(s, t, "门店甲", term=15)
            p1 = _prod(s, t, "SKU-001", "短保酸奶", cost=200)
            p2 = _prod(s, t, "SKU-002", "长保牛奶", cost=200)
            wh = _wh(s, t, "主仓", "main", True)
            # 缺金额退货单（单头为空且无明细行）-> 必披露
            _ret(s, t, batch, "RT-NULL", "2026-11-18", c1, amount=None)
            # 已取代的更早快照不可复活；最新快照日下多仓库/多品项并发保留
            s.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, expiry_date)"
                    " VALUES (:t, '2026-11-01', :w, :p1, 5, '2026-11-25'),"
                    "        (:t, '2026-11-20', :w, :p1, 10, '2026-11-28'),"
                    "        (:t, '2026-11-20', :w, :p2, 50, '2027-09-01')"
                ),
                {"t": t, "w": wh, "p1": p1, "p2": p2},
            )
            s.commit()

        with as_role(t, "finance-1", "finance") as s:
            rep = evaluate_safety_floor(s, t, as_of_date=AS_OF)
        assert any("RT-NULL" in d and "金额缺失" in d for d in rep.disclosures)
        near = [
            a
            for a in rep.alerts
            if a.invariant_id == "sf_06_verified_cost_inversion_and_near_expiry"
            and "临期" in a.detail
        ]
        assert any("2026-11-28" in a.detail for a in near)
        assert not any("2026-11-25" in a.detail for a in near)

    def test_md05_unassigned_never_false_blocks_and_bool_string_handled(self):
        snap = _clean_snapshot()
        # 移除客户 1 的全部归属（从未建归属而非过期）+ 订单 is_reversal="false"（字符串）
        snap["assignments"] = [a for a in snap["assignments"] if a["customer_id"] != 1]
        snap["sales_orders"][0]["is_reversal"] = "false"
        rep = scan_master_dirty_snapshot(snap, as_of_date=AS_OF)
        md05 = [f for f in rep.findings if f.check_id == "md_05_terminated_rep_orphan_customer"]
        assert md05
        assert md05[0].severity is DirtySeverity.HIGH
        assert rep.blocking_count == 0

    def test_sf01_overdue_order_without_ar_snapshot_never_dropped(self, seed, as_role):
        t = seed.tenant_id
        with seed.session() as s:
            batch = _batch(s, t)
            c1 = _cust(s, t, "无快照超期门店", term=15)
            _order(s, t, batch, "SO-NO-AR-OVERDUE", "2026-10-01", c1)
            s.commit()

        with as_role(t, "finance-1", "finance") as s:
            rep = evaluate_safety_floor(s, t, as_of_date=AS_OF)
        sf01 = [a for a in rep.alerts if a.invariant_id == "sf_01_ar_overdue_or_credit_breach"]
        assert any(
            a.amount_cents is None and "SO-NO-AR-OVERDUE" in a.evidence_docs for a in sf01
        )
        assert any("缺失应收快照" in d or "应收快照表为空" in d for d in rep.disclosures)

    def test_sf02_split_sub_threshold_payments_accumulate_per_billing_entity_without_netting(
        self, seed, as_role
    ):
        """Fable P1-7：同结算主体多笔小额收款拆单累计 >= 阈值必告警，且正负方向绝不对冲。"""
        t = seed.tenant_id
        with seed.session() as s:
            batch = _batch(s, t)
            hq = _cust(s, t, "拆单结算总部", role="chain_hq", term=15)
            st_a = _cust(s, t, "拆单门店甲", billing=hq)
            st_b = _cust(s, t, "拆单门店乙", billing=hq)
            so1 = _order(s, t, batch, "SO-SP-1", "2026-11-10", hq, delivery=st_a)
            so2 = _order(s, t, batch, "SO-SP-2", "2026-11-11", hq, delivery=st_b)
            so3 = _order(s, t, batch, "SO-SP-3", "2026-11-12", hq, delivery=st_a)
            # 两笔各差 +6000 cents（均 < 10000）+ 一笔反向 -6000 cents（不得对冲正缺口）
            p1 = _payment(s, t, batch, "PAY-SP-1", "2026-11-15", st_a, 16_000)
            _alloc(s, t, p1, so1, 10_000)
            p2 = _payment(s, t, batch, "PAY-SP-2", "2026-11-16", st_b, 16_000)
            _alloc(s, t, p2, so2, 10_000)
            p3 = _payment(s, t, batch, "PAY-SP-3", "2026-11-17", st_a, 10_000)
            _alloc(s, t, p3, so3, 16_000)
            s.commit()

        with as_role(t, "finance-1", "finance") as s:
            rep = evaluate_safety_floor(s, t, as_of_date=AS_OF, ar_gap_limit_cents=10_000)
        sf02 = [a for a in rep.alerts if a.invariant_id == "sf_02_payment_vs_ar_gap"]
        assert any(
            a.billing_customer_id == hq
            and a.amount_cents == 12_000
            and "PAY-SP-1" in a.evidence_docs
            and "PAY-SP-2" in a.evidence_docs
            for a in sf02
        )

    def test_empty_or_incomplete_snapshot_never_reports_complete_zero_dirty(self):
        """Fable P1-4：空/缺表快照必须返回 data_complete=False 且探针 blocking_dirty_count=None。"""
        rep_empty = scan_master_dirty_snapshot({}, as_of_date=AS_OF)
        assert rep_empty.data_complete is False
        assert len(rep_empty.unconfirmed_checks) == 8
        assert rep_empty.disclosures

        probe_res = probe_snapshot_dirty_checks({}, as_of_date=AS_OF)
        assert probe_res["data_complete"] is False
        assert probe_res["blocking_dirty_count"] is None
        assert len(probe_res["unconfirmed_checks"]) == 8

        # 全表存在但全为空列表 -> 同样 data_complete=False
        all_empty = {k: [] for k in _clean_snapshot()}
        rep_all_empty = scan_master_dirty_snapshot(all_empty, as_of_date=AS_OF)
        assert rep_all_empty.data_complete is False
        assert probe_snapshot_dirty_checks(all_empty, as_of_date=AS_OF)["blocking_dirty_count"] is (
            None
        )

    def test_md07_catches_active_substore_missing_role(self):
        """Fable P2-10：链锁活跃子门店缺 customer_role 不可漏检，且大小写 Confirmed 换算有效。"""
        snap = _clean_snapshot()
        snap["packs"][0]["status"] = "CONFIRMED"
        snap["customers"].append(
            {
                "customer_id": 10,
                "name": "连锁子店缺角色",
                "billing_customer_id": 1,
                "customer_role": "unknown",
                "payment_term_days": None,
                "platform_store_id": "PS-SUB",
            }
        )
        rep = scan_master_dirty_snapshot(snap, as_of_date=AS_OF)
        assert not any(f.check_id == "md_01_pack_conversion_missing" for f in rep.findings)
        md07 = [f for f in rep.findings if f.check_id == "md_07_missing_payment_term_or_role"]
        assert any("连锁子店缺角色" in f.detail and "customer_role" in f.detail for f in md07)

    def test_round2_sf01_zero_balance_overdue_disclosed_and_sf05_sf06_as_of_bound(
        self, seed, as_role
    ):
        """Round-2：sf_01 余额<=0但存超期单须披露；sf_05/sf_06 严格过滤未来日期单据。"""
        t = seed.tenant_id
        with seed.session() as s:
            batch = _batch(s, t)
            c1 = _cust(s, t, "零余额超期店", term=15)
            p1 = _prod(s, t, "SKU-FUT", "未来单品", cost=1000)
            pol = s.execute(
                text(
                    "INSERT INTO std_policies (tenant_id, name, valid_from, valid_to)"
                    " VALUES (:t, '过期活动', '2026-09-01', '2026-10-31')"
                    " RETURNING policy_id"
                ),
                {"t": t},
            ).scalar_one()
            # 1) 客户有超期订单但最新应收快照余额为 0 -> sf_01 显式披露
            _order(s, t, batch, "SO-OLD-ZERO", "2026-10-01", c1)
            s.execute(
                text(
                    "INSERT INTO std_ar_snapshots (tenant_id, snapshot_date, customer_id,"
                    " balance_cents) VALUES (:t, '2026-11-20', :c, 0)"
                ),
                {"t": t, "c": c1},
            )
            # 2) 未来日期（2026-11-28 > AS_OF 2026-11-20）的过期政策+倒挂单 -> sf_05/sf_06 不应检出
            fut_o = _order(s, t, batch, "SO-FUTURE-1", "2026-11-28", c1)
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents,"
                    "  is_free_gift, gift_promo_id)"
                    " VALUES (:t, :o, :p, '箱', 5, 500, '箱', 5, 1000, FALSE, :pol)"
                ),
                {"t": t, "o": fut_o, "p": p1, "pol": pol},
            )
            s.commit()

        with as_role(t, "finance-1", "finance") as s:
            rep = evaluate_safety_floor(s, t, as_of_date=AS_OF)
        assert any("SO-OLD-ZERO" in d and "应收快照余额" in d for d in rep.disclosures)
        assert not any("SO-FUTURE-1" in a.evidence_docs for a in rep.alerts)

    def test_round3_md05_delivery_store_priority_matches_sf01_blocks_orphan_under_hq(self):
        """Fable B P1-N1：订单同填总部 billing 与门店 delivery 时，遗留门店仍须命中 BLOCKING。"""
        base = {
            "customers": [
                {"customer_id": 1, "name": "直营总部", "customer_role": "house_account"},
                {"customer_id": 2, "name": "离职遗留门店A", "customer_role": "terminal"},
            ],
            "products": [{"product_id": 1, "sku": "SKU-1", "name": "测试品"}],
            "packs": [
                {
                    "pack_key": "PK-1",
                    "canonical_sku": "SKU-1",
                    "unit_name": "箱",
                    "base_unit": "瓶",
                    "units_per_trade": 12,
                    "gtin": "6900000000011",
                    "status": "confirmed",
                    "valid_from": "2026-01-01",
                    "valid_to": None,
                }
            ],
            "sales_orders": [
                {
                    "order_id": 1,
                    "doc_no": "SO-HQ-1",
                    "business_date": "2026-11-15",
                    "billing_customer_id": 1,
                    "delivery_store_id": 2,
                    "is_reversal": False,
                }
            ],
            "sales_order_lines": [
                {
                    "order_id": 1,
                    "product_id": 1,
                    "trade_unit": "箱",
                    "trade_qty": 2,
                    "trade_unit_price_cents": 2000,
                    "base_unit": "瓶",
                    "base_qty": 24,
                    "is_free_gift": False,
                    "gift_promo_id": None,
                }
            ],
            "assignments": [
                {
                    "customer_id": 2,
                    "rep_user_id": "rep-离职",
                    "valid_from": "2025-01-01",
                    "valid_to": "2026-01-01",
                }
            ],
            "policies": [],
            "ar_snapshots": [],
        }
        rep = scan_master_dirty_snapshot(base, as_of_date=AS_OF)
        assert rep.blocking_count >= 1
        md05 = [f for f in rep.findings if f.check_id == "md_05_terminated_rep_orphan_customer"]
        assert any(
            f.severity is DirtySeverity.BLOCKING and "离职遗留门店A" in f.detail for f in md05
        )
