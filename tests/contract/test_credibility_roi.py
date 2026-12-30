"""活动 ROI 的三窗完整性、实际零销量、核定净投入和对外结果。"""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text

from shangmao.api.advisor_harness import _synthesize_conversational_tool_digest
from shangmao.finance.v2_wave1 import evaluate_self_funded_campaign_roi, upsert_v2_fee_entry
from shangmao.instance import init_instance
from shangmao.mcp_server.tools import ShangmaoMcpToolset
from tests.contract.test_credibility import _coverage, _return, _sale
from tests.contract.test_target_profit_api_contract import _basic, _client_for
from tests.contract.test_wo60_mcp_tools_rls_contract import _viewer
from tests.contract.test_wo63_roi_query_contract import _roi_args, _seed_roi_world, _toolset

pytestmark = pytest.mark.contract
TARGET = "CAMP-WO63-T6"
WINDOWS = (("2026-10-01", "2026-10-10"), ("2026-11-01", "2026-11-05"), ("2026-11-06", "2026-11-08"))


def _world(seed, as_role, *, gap=None, scope="complete", ret=0, zero=False, advance=1500):
    w = _seed_roi_world(seed, as_role, with_fees=False)
    t, b, c, p = w["tenant_id"], w["batch_id"], w["customer_id"], w["product_id"]
    with seed.session() as s:
        if gap != "all":
            for first, last in WINDOWS:
                _coverage(s, t, b, first, last)
        if isinstance(gap, tuple):
            s.execute(
                text(
                    "DELETE FROM sync_batch_coverage WHERE tenant_id=:t "
                    "AND domain=:domain AND business_date=:day"
                ),
                {"t": t, "domain": gap[0], "day": gap[1]},
            )
        if ret:
            _return(s, t, b, c, p, "RT-01", "SO-WO63-REVIEW", "2026-11-08", ret)
        if zero:
            s.execute(
                text("DELETE FROM std_sales_orders WHERE tenant_id=:t AND doc_no='SO-WO63-REVIEW'"),
                {"t": t},
            )
        if gap == "pending":
            s.execute(
                text("""
                INSERT INTO std_returns(tenant_id,doc_no,business_date,posted_at,
                         customer_id,batch_id,return_status,header_return_amount_cents)
                VALUES(:t,'RT-待核','2026-11-08','2026-11-08',:c,:b,'pending',500)
            """),
                {"t": t, "b": b, "c": c},
            )
        if gap == "reverse":
            original = s.scalar(
                text(
                    "SELECT order_id FROM std_sales_orders WHERE tenant_id=:t "
                    "AND doc_no='SO-WO63-REVIEW'"
                ),
                {"t": t},
            )
            _sale(s, t, b, c, p, "REV", day="2026-11-09", qty=8, rev=original)
        s.commit()
    if scope != "absent":
        with as_role(t, "finance", "finance") as s:
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "合成往来",
                "陈列费",
                advanced_cents=advance,
                confirmed_comp_cents=500,
                evidence_status="complete" if scope == "no_voucher" else scope,
                voucher_no=None if scope == "no_voucher" else "ACT-01",
                voucher_amount_cents=None if scope == "no_voucher" else 500,
                campaign_id=TARGET,
                unique_offset_target="platform_or_promo_expense",
            )
    return w


def _direct(w, as_role, asof=None):
    t = w["tenant_id"]
    with as_role(t, "fin", "finance") as s:
        return evaluate_self_funded_campaign_roi(
            s,
            t,
            campaign_id=TARGET,
            campaign_period=WINDOWS[1],
            baseline_period=WINDOWS[0],
            product_ids=[w["product_id"]],
            customer_ids=[w["customer_id"]],
            **({"as_of_date": date.fromisoformat(asof)} if asof else {}),
        )


def _tool(w, tmp_path, asof=None):
    args = _roi_args(w)
    toolset = ShangmaoMcpToolset(
        lambda: _viewer(w["tenant_id"], "boss"),
        config_dir=tmp_path,
        query_scope={"as_of_date": asof} if asof else None,
    )
    result = toolset.get_roi_analysis(**args)
    response = _synthesize_conversational_tool_digest(
        [("get_roi_analysis", result, ())],
        {},
        "boss",
        query_plan={"metric": "roi", "relevant_tools": ["get_roi_analysis"]},
    )
    return result["data"], response


def _http(w, tmp_path, monkeypatch, asof):
    root = tmp_path / "roi-case"
    init_instance(root)
    with _client_for(w["tenant_id"], "finance", "finance", root, monkeypatch) as client:
        r = client.get(
            "/api/v2/finance/self-funded-roi",
            headers=_basic("finance"),
            params={
                "campaign_id": TARGET,
                "campaign_period": "..".join(WINDOWS[1]),
                "baseline_period": "..".join(WINDOWS[0]),
                "t_plus_days": 3,
                "product_ids": [w["product_id"]],
                "customer_ids": [w["customer_id"]],
                "as_of_date": asof,
            },
        )
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("domain", ["returns", "sales_lines"])
@pytest.mark.parametrize("day", ["2026-10-10", "2026-11-05", "2026-11-08", "2026-11-02"])
def test_single_day_gap_all_windows(seed, as_role, tmp_path, monkeypatch, domain, day):
    w = _world(seed, as_role, gap=(domain, day))
    report = _direct(w, as_role)
    assert report.roi is None
    assert report.health_status == "not_computable_incomplete_coverage"
    assert any(day in line for line in report.disclosures)
    data, reply = _tool(w, tmp_path)
    assert data["roi_status"] != "ok"
    assert data["roi_pct"] is None
    assert data["benefit_cents"] is None
    assert data["investment_cents"] == 1000
    assert day in reply
    assert "待核" in reply
    assert "已核算" not in reply
    assert "0%" not in reply
    route = _http(w, tmp_path, monkeypatch, "2026-11-08")
    assert route["health_status"] == report.health_status
    assert route["roi"] is None
    assert route["roi_pct"] is None


@pytest.mark.parametrize("case", ["pending", "expired", "no_voucher"])
def test_pending_fees_do_not_close(seed, as_role, tmp_path, monkeypatch, case):
    w = _world(seed, as_role, scope=case)
    report = _direct(w, as_role)
    assert report.roi is None
    assert report.health_status == "not_computable_unverified_fees"
    data, reply = _tool(w, tmp_path)
    assert data["roi_status"] == "insufficient_cost_evidence"
    assert data["investment_cents"] is None
    assert data["roi_pct"] is None
    assert "待核" in reply
    assert "已核算" not in reply
    route = _http(w, tmp_path, monkeypatch, "2026-11-08")
    assert route["health_status"] == report.health_status
    assert route["roi_pct"] is None


def test_covered_zero_review_is_real(seed, as_role, tmp_path):
    w = _world(seed, as_role, zero=True)
    report = _direct(w, as_role)
    assert report.roi == Decimal("-1.2")
    assert (
        report.review.gross_profit_cents == 0
    )
    assert (
        report.review_uplift_gross_profit_cents == -1200
    )
    data, reply = _tool(w, tmp_path)
    assert Decimal(data["roi_pct"]) == -120
    assert "已核算" in reply


def test_pending_return_header_not_a_confirmed_deduction(seed, as_role, tmp_path):
    w = _world(seed, as_role, gap="pending")
    report = _direct(w, as_role)
    assert report.health_status == "not_computable_incomplete_coverage"
    assert report.review.missing_cost_line_count == 0
    assert report.review.net_sales_cents == 8000
    data, reply = _tool(w, tmp_path)
    assert data["roi_pct"] is None
    assert "2026-11-08" in reply


def test_uncovered_full_return_still_pending(seed, as_role, tmp_path):
    w = _world(seed, as_role, gap="all", ret=8)
    data, reply = _tool(w, tmp_path)
    assert data["roi_pct"] is None
    assert "已核算" not in reply


@pytest.mark.parametrize(("ret", "pct"), [(0, 200), (8, -120), (3, 80), (5, 0)])
def test_covered_roi_control_whole_chain(seed, as_role, tmp_path, monkeypatch, ret, pct):
    w = _world(seed, as_role, ret=ret)
    report = _direct(w, as_role, "2026-11-08")
    data, reply = _tool(w, tmp_path, "2026-11-08")
    route = _http(w, tmp_path, monkeypatch, "2026-11-08")
    uplift = (8 - ret) * 400 - 1200
    assert report.review_uplift_gross_profit_cents == uplift == data["benefit_cents"]
    assert report.self_funded_net_investment_cents == 1000 == data["investment_cents"]
    assert report.roi == Decimal(route["roi"]) == Decimal(uplift) / 1000
    assert Decimal(data["roi_pct"]) == pct == Decimal(route["roi_pct"])
    assert data["roi_status"] == "ok"
    assert not data["missing_evidence"]
    assert "已核算" in reply


@pytest.mark.parametrize(
    ("gap", "scope", "advance", "asof", "status"),
    [
        (None, "absent", 1500, "2026-11-08", "missing_campaign_fees"),
        (None, "complete", 500, "2026-11-08", "nonpositive_net_investment"),
        (None, "complete", 1500, "2026-11-07", "review_not_due"),
        ("reverse", "complete", 1500, "2026-11-09", "post_review_reversal"),
        ("all", "complete", 1500, "2026-11-08", "incomplete_coverage"),
        ("pending", "complete", 1500, "2026-11-08", "incomplete_coverage"),
    ],
)
def test_other_blockers_whole_chain(
    seed, as_role, tmp_path, monkeypatch, gap, scope, advance, asof, status
):
    w = _world(seed, as_role, gap=gap, scope=scope, advance=advance)
    report = _direct(w, as_role, asof)
    data, reply = _tool(w, tmp_path, asof)
    route = _http(w, tmp_path, monkeypatch, asof)
    assert route["roi_status"] == data["roi_status"] == report.roi_status
    assert route["missing_evidence"] == data["missing_evidence"] == report.missing_evidence
    assert report.roi is None
    assert route["roi"] is None
    assert route["roi_pct"] is None
    assert (
        route["health_status"]
        == data["engine_status"]
        == report.health_status
        == f"not_computable_{status}"
    )
    assert data["roi_status"] != "ok"
    assert data["roi_pct"] is None
    assert "待核" in reply
    assert "已核算" not in reply
    assert "0%" not in reply
    if gap == "reverse":
        assert _direct(w, as_role, "2026-11-08").roi == Decimal("2")
    if gap == "all":
        assert data["benefit_cents"] is None
        assert data["investment_cents"] == 1000


def test_missing_scope_even_with_fees_and_full_coverage(seed, as_role, tmp_path):
    w = _world(seed, as_role)
    args = _roi_args(w)
    del args["product_ids"], args["customer_ids"]
    d = _toolset(w["tenant_id"], "boss", tmp_path).get_roi_analysis(**args)["data"]
    assert d["roi_status"] == "scope_mismatch"
    assert d["roi_pct"] is None


@pytest.mark.parametrize(("status", "pct"), [("ok", None), ("insufficient_benefit_evidence", 0)])
def test_contradictory_status_cannot_claim_calculated(status, pct):
    digest = _synthesize_conversational_tool_digest(
        [("get_roi_analysis", {"data": {"roi_status": status, "roi_pct": pct}}, ())], {}, "boss"
    )
    assert "待核" in digest
    assert "已核算" not in digest
    assert "0%" not in digest


@pytest.mark.parametrize("review_zero", [False, True])
def test_covered_campaign_real_zero_computes_with_disclosure(seed, as_role, tmp_path, review_zero):
    """活动期覆盖完整且真实零下单：不误锁 empty_window，披露真实零并按复盘期据实核算。"""
    w = _world(seed, as_role, zero=review_zero)
    with seed.session() as s:
        s.execute(
            text("DELETE FROM std_sales_orders WHERE tenant_id=:t AND doc_no='SO-WO63-CAMP'"),
            {"t": w["tenant_id"]},
        )
        s.commit()
    report = _direct(w, as_role, "2026-11-08")
    expected_roi = Decimal("-1.2") if review_zero else Decimal("2")
    assert report.health_status == "unconfigured_threshold"
    assert report.roi == expected_roi
    assert any("活动期" in d and "真实零" in d for d in report.disclosures)
    data, reply = _tool(w, tmp_path, "2026-11-08")
    assert data["roi_status"] == "ok"
    assert Decimal(data["roi_pct"]) == expected_roi * 100
    assert "已核算" in reply


def test_uncovered_campaign_zero_still_locks(seed, as_role):
    """活动期缺覆盖且零订单仍锁定 empty_window，不把未知当真实零。"""
    w = _world(seed, as_role, gap=("sales_lines", "2026-11-03"))
    with seed.session() as s:
        s.execute(
            text("DELETE FROM std_sales_orders WHERE tenant_id=:t AND doc_no='SO-WO63-CAMP'"),
            {"t": w["tenant_id"]},
        )
        s.commit()
    locked = _direct(w, as_role, "2026-11-08")
    assert locked.roi is None
    assert locked.health_status == "not_computable_empty_window"


def test_not_due_review_zero_reports_not_due(seed, as_role):
    """复盘期未到期且无订单报 review_not_due，而非误报 empty_window。"""
    w = _world(seed, as_role, gap=("returns", "2026-11-08"), zero=True)
    not_due = _direct(w, as_role, "2026-11-05")
    assert not_due.roi is None
    assert not_due.health_status == "not_computable_review_not_due"
