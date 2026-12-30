"""月结、三方对账、影子验收。控制数在合成单据之外固定。"""

import pytest
from sqlalchemy import text

from shangmao.eval_v2.blind_ab_and_shadow import evaluate_shadow_run_acceptance_db
from shangmao.finance.v2_wave1 import upsert_v2_fee_entry
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import ImportRejected, import_package
from shangmao.reconcile.freeze import FrozenConflict, freeze_period, recalc_and_disclose
from shangmao.reconcile.metrics import return_coverage_for_period
from shangmao.reconcile.reconcile import run_reconciliation
from tests.contract.test_credibility import NOV, _balances, _coverage, _sale, _seed_sales_world
from tests.contract.test_credibility_snapshots import _inv

pytestmark = pytest.mark.contract
CUTOFF = "2026-12-20T20:00:00+08:00"
MONTH = "2026-11"
ZERO = {"reported_net_sales_cents": 0, "reported_inventory_cents": 0, "reported_ar_cents": 0}


def _two_days(s, t):
    b, c, p, _ = _seed_sales_world(s, t)
    _sale(s, t, b, c, p, "NOV-1", day="2026-11-01")
    _sale(s, t, b, c, p, "NOV-2", day="2026-11-02", qty=2)
    _coverage(s, t, b, end="2026-11-02")
    return b


def _voucher(s, t, amount=1000):
    upsert_v2_fee_entry(
        s,
        t,
        MONTH,
        "合成厂",
        "合成凭证",
        confirmed_comp_cents=1000,
        voucher_no="C1",
        voucher_amount_cents=amount,
        unique_offset_target="platform_or_promo_expense",
        lifecycle_state="reconciled",
        evidence_status="complete",
    )


def _gate(s, t, **kwargs):
    report = evaluate_shadow_run_acceptance_db(s, t, period=MONTH, **kwargs)
    return next(g for g in report.gates if g.gate_id == "gate_01_reconcile_and_voucher")


def test_two_trading_days_cannot_freeze_a_month(seed):
    t = seed.tenant_id
    with seed.session() as s:
        _two_days(s, t)
        cov = return_coverage_for_period(s, t, **NOV)
        assert cov["complete"]
        assert not cov["comparable"]
        with pytest.raises(ValueError, match="2026-11-03") as exc_info:
            freeze_period(s, t, "net_sales", MONTH, cutoff_at=CUTOFF, **NOV)
        assert "sales_lines" in str(exc_info.value)


def test_legacy_partial_freeze_and_balanced_voucher(seed, as_role):
    t = seed.tenant_id
    with seed.session() as s:
        _two_days(s, t)
        s.execute(
            text("""INSERT INTO metric_frozen_snapshots
            (tenant_id,metric_name,period,value_cents,cutoff_at)
            VALUES(:t,'net_sales','2026-11',3000,:cutoff)"""),
            {"t": t, "cutoff": CUTOFF},
        )
        s.commit()
    with as_role(t, "boss", "boss") as s:
        _voucher(s, t)
        g = _gate(s, t)
        assert g.status == "insufficient_data", g
        assert "gross_profit_one" in g.detail


def test_empty_zeros_do_not_mean_signed_off(seed):
    with seed.session() as s:
        r = run_reconciliation(s, seed.tenant_id, **NOV, **ZERO)
        assert not r.all_matched, r
        assert len(r.checks) == 3, r.checks
        assert not r.numeric_match
        assert not r.evidence_complete
        assert not r.can_sign_off
        assert r.internal_gross_profit_one_cents == 0


def _calendar(t, start="2026-11-03", end="2026-12-01", status="no_trade"):
    return StandardPackage(
        t,
        f"{t}-cal-{start}-{end}",
        "2026-12-01T01:00:00+08:00",
        "合成日结",
        coverage=[
            {
                "domain": key,
                "status": status,
                "period_start": start,
                "period_end": end,
                "reason": "合成来源逐日对平",
            }
            for key in ("sales_lines", "returns")
        ],
    )


def _freeze(s, t, metric="net_sales", **kwargs):
    return freeze_period(s, t, metric, MONTH, **NOV, cutoff_at=CUTOFF, **kwargs)


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "no_control",
        "no_voucher",
        "diff",
        "imbalance",
        "legacy",
        "missing_gp",
        "changed",
        "late",
        "check_again",
    ],
)
def test_month_gate_controls(seed, as_role, case):
    t = seed.tenant_id
    with seed.session() as s:
        b = _two_days(s, t)
        pkg = _calendar(t)
        if case == "legacy":
            s.execute(
                text("""INSERT INTO metric_frozen_snapshots
                (tenant_id,metric_name,period,value_cents,cutoff_at)
                VALUES(:t,'net_sales','2026-11',3000,:cutoff)"""),
                {"t": t, "cutoff": CUTOFF},
            )
        result = import_package(s, pkg)
        assert not result.skipped_as_duplicate
        assert import_package(s, pkg).skipped_as_duplicate
        assert return_coverage_for_period(s, t, **NOV)["comparable"]
        if case != "legacy":
            control = None if case in ("no_control", "check_again") else 3000
            assert _freeze(s, t, reported_net_sales_cents=control) == 3000
            with pytest.raises(FrozenConflict):
                _freeze(s, t)
            assert recalc_and_disclose(s, t, "net_sales", MONTH, **NOV) is None
        if case != "missing_gp":
            assert _freeze(s, t, "gross_profit_one") == 1200
            assert recalc_and_disclose(s, t, "gross_profit_one", MONTH, **NOV) is None
        if case == "diff":
            s.execute(
                text("""INSERT INTO metric_recalc_diffs
                (tenant_id,metric_name,period,old_value_cents,new_value_cents,changed_doc_ids)
                VALUES(:t,'net_sales','2026-11',3000,3001,'{}')"""),
                {"t": t},
            )
        elif case == "changed":
            _coverage(s, t, b, start="2026-11-28", end="2026-11-28")
        elif case == "late":
            c, p = s.execute(
                text("""SELECT o.billing_customer_id,l.product_id
                FROM std_sales_orders o JOIN std_sales_order_lines l USING(order_id)
                WHERE o.tenant_id=:t LIMIT 1"""),
                {"t": t},
            ).one()
            _sale(s, t, b, c, p, "LATE", day="2026-11-01", price=1)
        s.commit()
    with as_role(t, "boss", "boss") as s:
        if case != "no_voucher":
            _voucher(s, t, 999 if case == "imbalance" else 1000)
        g = _gate(s, t, reported_net_sales_cents=3000 if case == "check_again" else None)
        if case in ("ok", "check_again"):
            assert g.status == "passed", g
            mismatch = _gate(s, t, reported_net_sales_cents=2999)
            assert mismatch.status == "failed"
            assert "1 分" in mismatch.detail
        elif case in ("diff", "imbalance"):
            assert g.status == "failed", g
            assert ("net_sales 1 分" if case == "diff" else "C1") in g.detail
        else:
            assert g.status == "insufficient_data", g
            assert {
                "no_voucher": "缺当期凭证",
                "no_control": "独立净销控制数",
                "missing_gp": "gross_profit_one",
                "legacy": "冻结时整月",
                "changed": "版本已变化",
                "late": "重算",
            }[case] in g.detail


@pytest.mark.parametrize("key", ["returns", "sales_lines"])
def test_one_day_or_one_domain_missing(seed, key):
    t = seed.tenant_id
    with seed.session() as s:
        _two_days(s, t)
        pkg = _calendar(t)
        next(c for c in pkg.coverage if c["domain"] == key)["period_end"] = "2026-11-30"
        import_package(s, pkg)
        with pytest.raises(ValueError, match=key + " 未核日期 2026-11-30"):
            _freeze(s, t)
        s.info["_smb_ro_cache_key"] = "same-scope"
        trading = return_coverage_for_period(s, t, **NOV)
        assert trading["comparable"] == (key == "returns")
        assert not return_coverage_for_period(s, t, **NOV, require_calendar=True).get("comparable")


@pytest.mark.parametrize(
    "case", ["overlap", "future", "reversed", "missing_reason", "contradiction", "unknown"]
)
def test_unsupported_calendar(seed, case):
    t = seed.tenant_id
    with seed.session() as s:
        _two_days(s, t)
        pkg = _calendar(t)
        if case == "overlap":
            pkg.coverage.append(pkg.coverage[0])
        elif case == "future":
            pkg.coverage[1]["period_end"] = "2026-12-15"
        elif case == "reversed":
            pkg.coverage[1]["period_end"] = "2026-10-20"
        elif case == "missing_reason":
            pkg.coverage[1].pop("reason")
        elif case == "contradiction":
            pkg.coverage[0]["period_start"] = "2026-11-02"
        elif case == "unknown":
            pkg.coverage[1]["status"] = "unknown"
            import_package(s, pkg)
            with pytest.raises(ValueError, match="returns"):
                _freeze(s, t)
            return
        with pytest.raises(ImportRejected):
            import_package(s, pkg)


def test_cutoff_bounds_and_one_cent_control(seed):
    with seed.session() as s:
        t = seed.tenant_id
        _two_days(s, t)
        import_package(s, _calendar(t))
        with pytest.raises(ValueError, match="完整自然月"):
            freeze_period(s, t, "net_sales", MONTH, "2026-11-01", "2026-11-03", CUTOFF)
        # 财务截点少一天；月底最后一秒和次日 UTC 截点的正向边界另测。
        with pytest.raises(ValueError, match=r"未核日期.*2026-11-30"):
            freeze_period(s, t, "net_sales", MONTH, **NOV, cutoff_at="2026-11-29T23:59:59+08:00")
        with pytest.raises(ValueError, match="1 分"):
            _freeze(s, t, reported_net_sales_cents=2999)
        assert (
            s.scalar(
                text("SELECT COUNT(*) FROM metric_frozen_snapshots WHERE tenant_id=:t"), {"t": t}
            )
            == 0
        )


@pytest.mark.parametrize(
    "case",
    [
        "zero",
        "ar",
        "inventory",
        "ar_stale",
        "coverage",
        "cost",
        "net_sales",
        "inventory_value",
        "ar_balance",
    ],
)
def test_external_checks_are_independent(seed, as_role, case):
    t = seed.tenant_id
    day = "2026-11-30"
    with seed.session() as s:
        if case != "coverage":
            import_package(s, _calendar(t, start="2026-11-01", status="closed"))
        stock = {"snapshot_scope": "partial" if case == "inventory" else "full"}
        if case == "cost":
            stock.update(book_value="", cost_source="missing")
        import_package(s, _inv(t, 1, day, [("SKU-A", 1 if case == "cost" else 0, stock)]))
        import_package(
            s,
            _balances(
                t,
                1,
                "2026-11-29" if case == "ar_stale" else day,
                {"甲": 0},
                "partial" if case == "ar" else "full",
            ),
        )
        s.commit()
    with as_role(t, "finance", "finance") as s:
        args = ZERO.copy()
        fields = {
            "net_sales": "reported_net_sales_cents",
            "inventory_value": "reported_inventory_cents",
            "ar_balance": "reported_ar_cents",
        }
        if case in fields:
            args[fields[case]] = 1
        r = run_reconciliation(s, t, **NOV, **args)
        assert len(r.checks) == 3
        assert r.internal_gross_profit_one_cents == 0
        assert r.can_sign_off == (case == "zero"), r
        assert r.evidence_complete == (case == "zero" or case in fields), r
        if case in fields:
            assert [(c.name, c.diff_cents) for c in r.checks if not c.matched] == [(case, -1)]
        elif case == "zero":
            assert r.numeric_match
            assert r.all_matched
        else:
            assert sum(not c.can_sign_off for c in r.checks) == 1, r
            if case == "cost":
                assert r.missing_cost_skus == 1
                assert not r.checks[1].evidence_complete


@pytest.mark.parametrize("cutoff", ["2026-11-30T23:59:59+08:00", "2026-12-01T00:00:00Z"])
def test_month_close_uses_posting_not_export_clock(seed, cutoff):
    """12月导出11月账套，单据截点仍为11月底。缺一天的覆盖另测。"""
    with seed.session() as s:
        t = seed.tenant_id
        _two_days(s, t)
        import_package(s, _calendar(t))
        assert (
            freeze_period(
                s, t, "net_sales", MONTH, **NOV, cutoff_at=cutoff, reported_net_sales_cents=3000
            )
            == 3000
        )


def test_post_close_return_needs_disclosure_and_new_control(seed, as_role):
    from tests.contract.test_credibility import _return

    t = seed.tenant_id
    with seed.session() as s:
        b = _two_days(s, t)
        import_package(s, _calendar(t))
        c, p = s.execute(
            text("""SELECT o.billing_customer_id,l.product_id FROM std_sales_orders o
            JOIN std_sales_order_lines l USING(order_id) WHERE o.tenant_id=:t LIMIT 1"""),
            {"t": t},
        ).one()
        assert _freeze(s, t, reported_net_sales_cents=3000) == 3000
        assert _freeze(s, t, "gross_profit_one") == 1200
        s.commit()
    with seed.session() as s:
        _return(s, t, b, c, p, "RETURN-NOV", "NOV-2", "2026-11-02")
        s.commit()
    with seed.session() as s:
        for metric, old, new in [("net_sales", 3000, 2000), ("gross_profit_one", 1200, 800)]:
            change = recalc_and_disclose(s, t, metric, MONTH, **NOV)
            assert (change.old_value_cents, change.new_value_cents) == (old, new)
            assert change.changed_doc_refs == ["return:RETURN-NOV"]
            assert change.disclosed
            assert recalc_and_disclose(s, t, metric, MONTH, **NOV) is None
        s.commit()
    with as_role(t, "boss", "boss") as s:
        _voucher(s, t)
        assert _gate(s, t).status == "insufficient_data"
        assert _gate(s, t, reported_net_sales_cents=2000).status == "passed"


def test_invalid_recalculation_does_not_replace_a_whole_month(seed):
    t = seed.tenant_id
    with seed.session() as s:
        _two_days(s, t)
        import_package(s, _calendar(t))
        assert _freeze(s, t) == 3000
        with pytest.raises(ValueError, match="期间"):
            recalc_and_disclose(s, t, "net_sales", MONTH, "2026-11-01", "2026-11-02")
        s.execute(
            text("""UPDATE sync_batch_coverage SET status='unknown'
            WHERE tenant_id=:t AND domain='returns' AND business_date='2026-11-03'"""),
            {"t": t},
        )
        with pytest.raises(ValueError, match="2026-11-03"):
            recalc_and_disclose(s, t, "net_sales", MONTH, **NOV)
        assert (
            s.scalar(
                text("SELECT value_cents FROM metric_frozen_snapshots WHERE tenant_id=:t"), {"t": t}
            )
            == 3000
        )


def test_missing_cost_kept_in_frozen_trace_but_no_acceptance(seed, as_role):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, _, q = _seed_sales_world(s, t)
        _sale(s, t, b, c, q, "NO-COST", qty=2, cost=None)
        _coverage(s, t, b)
        _freeze(s, t, reported_net_sales_cents=2000)
        _freeze(s, t, "gross_profit_one")
        meta = s.scalar(
            text("""SELECT cost_coverage FROM metric_frozen_snapshots
            WHERE tenant_id=:t AND metric_name='gross_profit_one'"""),
            {"t": t},
        )
        assert meta["missing_cost_lines"] == 1
        assert meta["all_cost_missing"] is True
        assert meta["excluded_revenue_cents"] == 2000
        assert meta["covered_cost_lines"] == 0
        s.commit()
    with as_role(t, "fin", "finance") as s:
        _voucher(s, t)
        g = _gate(s, t)
        assert g.status == "insufficient_data"
        assert "毛利一" in g.detail
