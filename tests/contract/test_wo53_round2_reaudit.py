"""WO-53 二轮对抗复审全量回归契约（财务/ERP、AI 参谋跨线、行动闭环、雷达与回测）。"""

from __future__ import annotations

import csv
import json
import runpy
import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.actions.loop import (
    create_action_from_signal,
    upsert_signal_event,
    verify_and_close_action,
)
from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries_core import CockpitFilters
from shangmao.api.cockpit_queries_l23 import query_finance, query_procurement
from shangmao.api.cockpit_queries_overview import query_overview
from shangmao.connectors.adapters.dealer_bundle import (
    build_standard_package_from_dealer_bundle,
)
from shangmao.connectors.auto_fetch import import_existing_bundle
from shangmao.db.session import rls_session
from shangmao.demo import seed_demo
from shangmao.diagnosis.growth_skills import diagnose_whitespace_from_db
from shangmao.eval_v2.blind_ab_and_shadow import evaluate_shadow_run_acceptance_db
from shangmao.eval_v2.rolling_backtest import run_erp_rolling_backtest_db
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.reconcile.cost_evidence import over_returned_source_lines_sql
from shangmao.reconcile.metrics import gross_profit_one_cents
from shangmao.roles.scm import detect_stock_commit_gaps
from shangmao.sales.local_fallback_lists import (
    compute_local_churn_alerts,
    compute_local_restock_due,
)
from shangmao.targets.models import BrandPlanUpsertRequest, classify_target_period
from shangmao.targets.service import query_target_profit_overview, upsert_brand_plan

pytestmark = pytest.mark.contract
_ZP = runpy.run_path(str(Path(__file__).resolve().parents[2] / "fetchers/zhoupu/import_data.py"))
_A_BASE = {
    "orderId": "S",
    "lineNo": "3",
    "orderDate": "2026-11-16",
    "consumerId": "C",
    "consumerName": "合成店",
    "goodsId": "A",
    "goodsName": "货",
    "baseUnitName": "瓶",
    "financeSalesBaseQuantity": 10,
    "financeSalesAmount": 100,
    "financeCostAmount": 60,
}
_I_BASE = {
    "sku_id": "A",
    "sku_name": "货",
    "warehouse": "主仓",
    "quantity": "10",
    "unit_cost": "9.00",
    "total_value": "90.00",
    "stocktake_at": "2026-11-16",
    "available_quantity": "10",
}


def _pack_zhoupu(
    seed, tmp_dir: Path, sales_rows: list[dict] | None = None, inv_rows: list[dict] | None = None
):
    tmp_dir.mkdir(parents=True, exist_ok=True)
    if sales_rows:
        norm_s = _ZP["normalize_sales_rows"](sales_rows, {}, {}, "")
        _ZP["write_csv_with_header"](tmp_dir / "sales.csv", norm_s, _ZP["SALES_COLUMNS"])
    else:
        _ZP["write_csv_with_header"](tmp_dir / "sales.csv", [], _ZP["SALES_COLUMNS"])
    if inv_rows:
        cols = list(inv_rows[0].keys())
        with (tmp_dir / "inventory.csv").open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            for row in inv_rows:
                w.writerow(row)
    else:
        _ZP["write_csv_with_header"](tmp_dir / "inventory.csv", [], _ZP["INVENTORY_COLUMNS"])
    _ZP["write_csv_with_header"](tmp_dir / "stores.csv", [], _ZP["STORES_COLUMNS"])
    with seed.session() as s:
        return import_existing_bundle(
            tmp_dir, system="zhoupu", tenant_id=seed.tenant_id, session=s
        )


def _proc_kpi(s, t: str, period=("2026-11-01", "2026-12-01", "2026-11-30")):
    v = ViewerContext(t, "fin-1", "finance", False)
    return query_procurement(
        s,
        v,
        CockpitFilters(period_start=period[0], period_end=period[1], as_of_date=period[2]),
    ).data


@pytest.mark.parametrize(
    ("n_exp", "raw_avail"),
    [
        (0, 10),
        (1, 10),
        (8, 10),
        (8, 2),
        (8, 0),
    ],
)
def test_x01_mixed_lot_sellable_qty_and_stockout_consistent(
    seed, as_role, tmp_path: Path, n_exp: int, raw_avail: int
) -> None:
    """X01：混批过期扣除后，经营可售量、可售天数与缺货状态全链路保持同口径。"""
    fresh = 10 - n_exp
    lots = [
        {
            "expiry_date": "2026-11-28",
            "on_hand": str(n_exp),
            "available": str(n_exp if raw_avail == 10 else 0),
        },
        {
            "expiry_date": "2027-06-01",
            "on_hand": str(fresh),
            "available": str(fresh if raw_avail > 0 else 0),
        },
    ]
    inv = dict(
        _I_BASE,
        available_quantity=str(raw_avail),
        expiry_date="2026-11-28" if n_exp else "2027-06-01",
        expiry_lots=json.dumps([lot for lot in lots if int(lot["on_hand"]) > 0]),
    )
    sale = dict(_A_BASE, financeSalesBaseQuantity=30, financeSalesAmount=300, financeCostAmount=180)
    _pack_zhoupu(seed, tmp_path, [sale], [inv])
    with as_role(seed.tenant_id, "fin-1", "finance") as s:
        proc = _proc_kpi(s, seed.tenant_id)
    it = proc["stock_items"][0]
    usable = min(fresh, raw_avail)
    assert float(proc["expired_dead_stock"]["total_qty"]) == float(n_exp)
    assert Decimal(it["available"]) == Decimal(usable)
    assert it["days_of_supply"] == float(usable)
    assert proc["kpi"]["stockout_risk"] == int(usable < 7)


@pytest.mark.parametrize("qty", [(10, 0), (7, 3), (7, 6), (13, 0)])
def test_x08_and_x04_over_cumulative_over_return_withholds_excess_cost(
    seed, as_role, tmp_path: Path, qty: tuple[int, int]
) -> None:
    """X08：跨期或分拆退货累计超过原单数量时，保留退款额，成本与毛利转待核，红冲拉回后恢复。"""
    _pack_zhoupu(seed, tmp_path / "a", [_A_BASE])
    ret_rows = []
    for idx, n in enumerate(qty):
        if n:
            ret_rows.append(
                dict(
                    _A_BASE,
                    orderId=f"R{idx}",
                    lineNo="R1",
                    orderDate="2026-12-05",
                    financeSalesBaseQuantity=-n,
                    financeSalesAmount=-10 * n,
                    financeCostAmount=6 * n,
                    originalSalesOrderNo="S",
                    originalSalesOrderLineNo="3",
                )
            )
    _pack_zhoupu(seed, tmp_path / "b", ret_rows)
    with as_role(seed.tenant_id, "fin-1", "finance") as s:
        v = ViewerContext(seed.tenant_id, "fin-1", "finance", False)
        fin = query_finance(
            s,
            v,
            CockpitFilters(
                period_start="2026-12-05", period_end="2026-12-06", as_of_date="2026-12-05"
            ),
        ).data["kpi"]
        assert fin["net_sales_cents"] == -1000 * sum(qty)
        if sum(qty) <= 10:
            assert fin["gross_profit_one_cents"] == -400 * sum(qty)
            assert fin["cost_coverage_status"] == "complete"
        else:
            assert fin["gross_profit_one_cents"] is None
            gp1, miss_cnt, _ = gross_profit_one_cents(
                s, seed.tenant_id, "2026-12-05", "2026-12-06"
            )
            assert gp1 == 0
            assert miss_cnt == len([n for n in qty if n])
            # 历史 11 月仍可正常核算（不被 12 月未来退货回溯破坏）
            nov_gp1, nov_miss, _ = gross_profit_one_cents(
                s, seed.tenant_id, "2026-11-01", "2026-12-01"
            )
            assert nov_gp1 == 4000
            assert nov_miss == 0

            # X04_over 恢复：追加一条已确认的退货红冲，使累计净退货回落到 <= 10 时自动恢复成本与毛利
            rev_excess = sum(qty) - 10
            with seed.session() as s2, s2.begin():
                import_package(
                    s2,
                    StandardPackage(
                        seed.tenant_id,
                        "ledger",
                        "2026-12-06T00:00:00+08:00",
                        "x04-over-rev",
                        {
                            "returns": [
                                {
                                    "doc_no": "R_REV",
                                    "business_date": "2026-12-05",
                                    "customer_name": "合成店",
                                    "is_reversal": True,
                                    "return_status": "confirmed",
                                }
                            ],
                            "return_lines": [
                                {
                                    "doc_no": "R_REV",
                                    "line_no": "1",
                                    "sku": "A",
                                    "order_doc_no": "S",
                                    "order_line_no": "3",
                                    "trade_unit": "瓶",
                                    "trade_qty": str(rev_excess),
                                    "trade_unit_price": "10",
                                    "base_unit": "瓶",
                                    "base_qty": str(rev_excess),
                                }
                            ],
                        },
                        coverage=[
                            {
                                "domain": "returns",
                                "business_date": "2026-12-05",
                                "status": "complete",
                            }
                        ],
                    ),
                )
            fin_rec = query_finance(
                s,
                v,
                CockpitFilters(
                    period_start="2026-12-05", period_end="2026-12-06", as_of_date="2026-12-05"
                ),
            ).data["kpi"]
            assert fin_rec["net_sales_cents"] == -1000 * 10
            assert fin_rec["gross_profit_one_cents"] == -400 * 10
            assert fin_rec["cost_coverage_status"] == "complete"


@pytest.mark.parametrize("mode", ["full", "partial", "cross", "none"])
def test_x06_targets_partial_and_cross_month_reversals_aligned(
    seed, as_role, mode: str
) -> None:
    """X06：部分红冲与跨月红冲后，品牌目标净销、完成率与财务/总览口径完全对齐。"""
    t = seed.tenant_id
    h = {"doc_no": "S", "business_date": "2026-11-16", "customer_name": "店"}
    line = {
        "doc_no": "S",
        "sku": "A",
        "trade_unit": "瓶",
        "trade_qty": "3",
        "trade_unit_price": "10",
        "base_unit": "瓶",
        "base_qty": "3",
        "unit_cost": "6",
        "cost_amount": "18",
    }
    headers = [h, dict(h, doc_no="OTHER")]
    lines = [line, dict(line, doc_no="OTHER")]
    if mode != "none":
        headers.append(
            dict(
                h,
                doc_no="REV",
                original_doc_no="S",
                is_reversal=True,
                business_date="2026-12-02" if mode == "cross" else "2026-11-17",
            )
        )
        cnt = 1 if mode == "partial" else 3
        lines.append(
            dict(
                line,
                doc_no="REV",
                trade_qty=str(cnt),
                base_qty=str(cnt),
                cost_amount=str(6 * cnt),
            )
        )
    if mode == "cross":
        headers.append(dict(h, doc_no="DEC", business_date="2026-12-03"))
        lines.append(dict(line, doc_no="DEC"))
    tables = {
        "customers": [{"name": "店", "external_code": "C", "customer_role": "terminal"}],
        "products": [{"name": "合成货", "sku": "A", "base_category": "食"}],
        "sales_orders": headers,
        "sales_order_lines": lines,
    }
    cov = [
        {"domain": "returns", "business_date": d, "status": "complete"}
        for d in sorted({i["business_date"] for i in headers})
    ]
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                t, "ledger", "2026-12-05T18:00:00+08:00", "audit", tables, coverage=cov
            ),
        )
    period = (
        ("2026-12-01", "2027-01-01", "2026-12-31")
        if mode == "cross"
        else ("2026-11-01", "2026-12-01", "2026-11-30")
    )
    want_cnt = {"full": 3, "partial": 5, "cross": 0, "none": 6}[mode]
    want_amt = want_cnt * 1000
    want_gp1 = want_cnt * 400
    with as_role(t, "boss-1", "boss") as s:
        v = ViewerContext(t, "boss-1", "boss", False)
        upsert_brand_plan(
            s,
            v,
            BrandPlanUpsertRequest(
                period=period[0][:7],
                brand_key="cat:食",
                brand_display="食",
                target_basis="net_sales",
                target_amount_cents=10_000,
                std_front_gm_bps=4000,
                std_source="boss_confirmed",
                owner_name="老板",
                note="",
            ),
        )
        flt = CockpitFilters(period_start=period[0], period_end=period[1], as_of_date=period[2])
        fin = query_finance(s, v, flt).data["kpi"]
        ov = query_overview(s, v, flt).data["kpi"]
        tp = query_target_profit_overview(
            s,
            v,
            classify_target_period(
                period_start=period[0],
                period_end=period[1],
                as_of_date=period[2],
                today_sh=date(2026, 12, 31),
            ),
        )
        b = next(row for row in tp.brands if row.brand_key == "cat:食")
        assert fin["net_sales_cents"] == ov["net_sales_cents"] == want_amt
        assert b.net_sales_cents == want_amt
        if mode == "cross":
            assert b.cost_coverage_status == "locked"
            assert b.margin_lock_reason == "cross_period_reversal"
            assert b.front_gp1_cents is None
        else:
            assert b.front_gp1_cents == want_gp1
            assert b.completion_pct == Decimal(str(round(want_amt / 100, 1)))


@pytest.mark.parametrize(
    "mode", ["whole_cent", "micro", "rounded", "whole", "lot_conflict", "lot_missing"]
)
def test_x07_lot_precision_and_conflict_disclosure(
    seed, as_role, tmp_path: Path, mode: str
) -> None:
    """X07：厘级批次单价先乘后舍入不翻倍，批次单价与账面总值冲突时整批标待核。"""
    q, unit, past = 12000, Decimal(".005"), 3000
    if mode == "whole_cent":
        unit = Decimal(".01")
    elif mode == "micro":
        unit = Decimal(".004")
    elif mode == "whole":
        past = q
    elif mode in ("lot_conflict", "lot_missing"):
        q, unit, past = 10, Decimal("9"), 2
    lots = [{"expiry_date": "2026-11-28", "on_hand": str(past), "available": str(past)}]
    if q > past:
        lots.append(
            {"expiry_date": "2027-06-01", "on_hand": str(q - past), "available": str(q - past)}
        )
    if mode == "lot_conflict":
        lots[0]["unit_cost_cents"] = "6000"
    row = dict(
        _I_BASE,
        quantity=str(q),
        available_quantity=str(q),
        unit_cost=str(unit),
        total_value=str(q * unit),
        expiry_lots=json.dumps(lots),
        expiry_date=lots[0]["expiry_date"],
    )
    if mode == "lot_missing":
        row["expiry_lots"] = json.dumps(
            [
                {"expiry_date": "2026-11-28", "on_hand": "1"},
                {"expiry_date": "2026-11-27", "on_hand": "1"},
            ]
        )
    _pack_zhoupu(seed, tmp_path, [], [row])
    with as_role(seed.tenant_id, "fin-1", "finance") as s:
        kpi = _proc_kpi(s, seed.tenant_id)["kpi"]
    if mode == "lot_conflict":
        assert kpi["expired_dead_stock_value_cents"] is None
        assert kpi["sellable_inventory_value_cents"] is None
    else:
        exp_c = int(past * unit * 100)
        tot_c = int(q * unit * 100)
        assert kpi["inventory_value_cents"] == tot_c
        assert kpi["expired_dead_stock_value_cents"] == exp_c
        assert kpi["sellable_inventory_value_cents"] == tot_c - exp_c


@pytest.mark.parametrize("mode", ["confirm", "cancel", "default", "replay"])
def test_x09_auto_fetch_status_changes_not_misreported_as_unapplied(
    seed, as_role, tmp_path: Path, mode: str
) -> None:
    """X09：状态转正与整单作废已落库时不误报“默认保留原单未覆盖”；真未覆盖才提示。"""
    a = dict(_A_BASE)
    b = dict(_A_BASE)
    if mode == "confirm":
        a["orderStateName"] = "待财务确认"
    elif mode == "cancel":
        b["orderStateName"] = "已取消"
    elif mode in ("default", "replay"):
        b["financeSalesAmount"] = 110
    _pack_zhoupu(seed, tmp_path / "a", [a])
    res = _pack_zhoupu(seed, tmp_path / "b", [b])
    if mode == "replay":
        with seed.session() as s:
            import_existing_bundle(
                tmp_path / "b",
                system="zhoupu",
                session=s,
                tenant_id=seed.tenant_id,
                allow_confirmed_update=True,
            )
        with seed.session() as s:
            res = import_existing_bundle(
                tmp_path / "b",
                system="zhoupu",
                session=s,
                tenant_id=seed.tenant_id,
                allow_confirmed_update=True,
            )
    assert ("默认保留原单未覆盖" in res.message) == (mode == "default")
    assert res.skipped_as_duplicate == (mode == "replay")


def test_r2_advisor_followups_company_reset_unknown_and_cross_line_sales(
    seed, as_role, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2：覆盖长追问(>8字)、显式回退全公司、大小写 SKU、未知实体澄清与业务员跨线拒答。"""
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo53-r2-test-00000000000000000")
    with seed.session() as s, s.begin():
        seed_demo(s)
    ai_advisor.reset_advisor_rate_limits()

    with TestClient(create_app()) as client:

        def ask(msg: str, prev: dict | None = None) -> dict:
            body: dict = {"message": msg, "advisor_channel": "local", "allow_llm_polish": False}
            if prev:
                body["prev_intent"] = prev["intent"]
                body["prev_scope"] = prev["query_scope"]
                body["prev_turn_ts"] = int(datetime.now(UTC).timestamp())
            resp = client.post(
                "/api/workbench/advisor/chat",
                params={
                    "demo": 1,
                    "period_start": "2026-09-01",
                    "period_end": "2026-10-01",
                    "as_of_date": "2026-09-30",
                },
                headers={"X-SMB-CSRF": "1"},
                json=body,
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

        # X16 长指代追问商品毛利
        q1 = ask("清润绿茶的净销售额是多少？")
        q2 = ask("那这个商品的毛利是多少？", prev=q1)
        assert q2["query_scope"].get("sku") == q1["query_scope"].get("sku")
        assert "104,727.26" not in q2["reply"]

        # X18 & X38 显式切回全公司清除商品/门店筛选
        ai_advisor.reset_advisor_rate_limits()
        q3 = ask("那全公司呢？", prev=q1)
        assert q3["query_scope"].get("sku") is None
        assert "489,148.26" in q3["reply"]

        # X21 & X22 长指代追问门店 + 切回全公司净销
        ai_advisor.reset_advisor_rate_limits()
        s1 = ask("城东青禾便利店的净销售额是多少？")
        assert "铺货率" not in s1["reply"]
        s2 = ask("那这家店的毛利是多少？", prev=s1)
        assert s2["query_scope"].get("store_key") == s1["query_scope"].get("store_key")
        assert "【门店" in s2["reply"]
        assert "铺货率" not in s2["reply"]
        s3 = ask("那全公司净销呢？", prev=s1)
        assert s3["query_scope"].get("store_key") is None
        assert "489,148.26" in s3["reply"]

        # X24 & X25 未知门店/未知商品主动澄清，绝不回落全公司数字
        ai_advisor.reset_advisor_rate_limits()
        u1 = ask("西桥超市的净销售额是多少？")
        u2 = ask("商品白桃乌龙的毛利是多少？")
        assert not u1.get("metrics")
        assert "西桥超市" in u1["reply"]
        assert not u2.get("metrics")
        assert "白桃乌龙" in u2["reply"]

    # X27 大小写不敏感 SKU + X32 跨线业务员问他人门店拒答
    t = seed.tenant_id
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wo53-r2-adv', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"adv-{t}"},
            ).scalar_one()
        )
        pid = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'PEAR03', '秋梨膏', '饮料', 200) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        c_a = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '南门超市', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        c_b = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '北门超市', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        for rep_uid, cid in (("sales-a", c_a), ("sales-b", c_b)):
            db.execute(
                text(
                    "INSERT INTO std_assignments"
                    " (tenant_id, customer_id, rep_user_id, assignment_source,"
                    "  import_batch_id, valid_from)"
                    " VALUES (:t, :c, :r, 'erp_master', :b, '2026-01-01')"
                ),
                {"t": t, "c": cid, "r": rep_uid, "b": bid},
            )
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status)"
                        " VALUES (:t, :dn, '2026-09-12', now(), :c, :c, :b, 'confirmed')"
                        " RETURNING order_id"
                    ),
                    {"t": t, "dn": f"SO-{rep_uid}", "c": cid, "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                    " VALUES (:t, :o, :p, '瓶', 10, 1000, '瓶', 10, 2000)"
                ),
                {"t": t, "o": oid, "p": pid},
            )
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " VALUES (:t, :b, 'returns', '2026-09-12', 'complete', 'test')"
            ),
            {"t": t, "b": bid},
        )
        db.commit()

    pwd = secrets.token_urlsafe(16)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)
    with TestClient(create_app(local_identity=(t, "boss-1", "boss"))) as boss_cli:
        r_lower = boss_cli.post(
            "/api/workbench/advisor/chat",
            params={
                "local": 1,
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
            },
            auth=("boss-1", pwd),
            headers={"X-SMB-CSRF": "1"},
            json={
                "message": "SKU pear03 毛利是多少？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_lower.status_code == 200
        assert r_lower.json()["query_scope"].get("sku") == "PEAR03"

    with TestClient(create_app(local_identity=(t, "sales-a", "sales"))) as rep_cli:
        r_xline = rep_cli.post(
            "/api/workbench/advisor/chat",
            params={
                "local": 1,
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
            },
            auth=("sales-a", pwd),
            headers={"X-SMB-CSRF": "1"},
            json={
                "message": "北门超市的净销售额是多少？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_xline.status_code == 200
        rep_body = r_xline.json()
        assert not rep_body.get("metrics")
        # 0039 std_customers 片区 RLS 下业务员彻底不可见他区门店（零存在性泄露）
        assert "未在当前账本中找到" in rep_body["reply"]
        assert "0.00" not in rep_body["reply"]


def test_p01_p02_same_day_order_reopen_kpi_and_window_coverage(seed, as_role) -> None:
    """P-01 同日先后时序 + 信号重开扣除月度门禁；P-02 order_count/active_store_count 全覆盖检查。"""
    t = seed.tenant_id
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    t01 = datetime.combine(today, datetime.min.time(), ZoneInfo("Asia/Shanghai")) + timedelta(
        hours=1
    )
    t04 = t01 + timedelta(hours=3)
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, :c, 'wo53-p012', :h) RETURNING batch_id"
                ),
                {"t": t, "c": t04, "h": f"p012-{t}"},
            ).scalar_one()
        )
        wh = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        prod = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-A', '水', '饮料', 500) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cust = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '闭环店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cust2 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '闭环二店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        snap_id = int(
            db.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id,"
                    "  on_hand, allocated, available, synced_at)"
                    " VALUES (:t, :d, :w, :p, -80, 0, -80, :ts) RETURNING snapshot_id"
                ),
                {"t": t, "d": today, "w": wh, "p": prod, "ts": t04},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_stock_counts"
                " (tenant_id, doc_no, business_date, batch_id,"
                "  warehouse_name, posted_at, synced_at)"
                " VALUES (:t, 'SC-OLD', :d, :b, '主仓', :ts, :ts)"
            ),
            {"t": t, "d": today, "b": bid, "ts": t01},
        )
        db.execute(
            text(
                "INSERT INTO std_stock_count_lines"
                " (tenant_id, doc_no, business_date, batch_id,"
                "  line_no, sku, counted_qty, posted_at)"
                " VALUES (:t, 'SC-OLD', :d, :b, '1', 'SKU-A', 4, :ts)"
            ),
            {"t": t, "d": today, "b": bid, "ts": t01},
        )
        # 基期 1 单(cust)、观测期 2 单(cust + cust2)，其中基期缺一天覆盖（未写满 7 天）
        for dn, bd, cid_row in (
            ("O-BASE", today - timedelta(days=8), cust),
            ("O-OBS1", today - timedelta(days=2), cust),
            ("O-OBS2", today - timedelta(days=1), cust2),
        ):
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status)"
                        " VALUES (:t, :dn, :bd, now(), :c, :c, :b, 'confirmed') RETURNING order_id"
                    ),
                    {"t": t, "dn": dn, "bd": bd, "c": cid_row, "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '瓶', 1, 1000, '瓶', 1)"
                ),
                {"t": t, "o": oid, "p": prod},
            )
        for offset in range(14):
            if offset == 11:
                continue  # 漏报基期某一天
            db.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " VALUES (:t, :b, 'sales_lines', :d, 'complete', 'test')"
                ),
                {"t": t, "b": bid, "d": today - timedelta(days=offset)},
            )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        sig_a = upsert_signal_event(
            s,
            t,
            dedup_key="p01-old-count",
            signal_code="sf_03",
            entity_type="warehouse",
            entity_id=f"INV-{snap_id}",
            severity="critical",
            title="负库",
            detail="主仓负库",
        )
        act_a = create_action_from_signal(
            s,
            t,
            signal_id=sig_a.signal_id,
            card_id="SC-09",
            selected_option="opt_spot_inventory_count",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=today,
            as_of_date=today,
        )
        # 01:00 旧盘点即使在快照已归正后提交也绝不能核销 04:00 的负库存信号
        with seed.session() as db2:
            db2.execute(
                text(
                    "UPDATE std_inventory_snapshots SET on_hand = 4, available = 4"
                    " WHERE tenant_id = :t AND snapshot_id = :sid"
                ),
                {"t": t, "sid": snap_id},
            )
            db2.commit()

    with as_role(t, "boss-1", "boss") as s:
        with pytest.raises(ValueError, match="异常库存尚未解决"):
            verify_and_close_action(
                s,
                t,
                action_id=act_a.action_id,
                closed_by="boss-1",
                as_of_date=today,
                evidence={
                    "doc_type": "stock_count",
                    "erp_doc_nos": ["SC-OLD"],
                    "verified_at": str(today),
                },
            )
        s.rollback()

    with as_role(t, "boss-1", "boss") as s:
        # 用新盘点单直接核销 act_a；关闭后若信号重开（open），月度 A 级关闭率绝不能算通过
        # SC-OLD 在 01:00，库存异常在 04:00。新盘点的单头与明细均须晚于异常。
        new_count_at = t04 + timedelta(hours=1)
        with seed.session() as db2:
            db2.execute(
                text(
                    "INSERT INTO std_stock_counts"
                    " (tenant_id, doc_no, business_date, batch_id,"
                    "  warehouse_name, posted_at, synced_at)"
                    " VALUES (:t, 'SC-NEW', :d, :b, '主仓', :count_at, :count_at)"
                ),
                {"t": t, "d": today, "b": bid, "count_at": new_count_at},
            )
            db2.execute(
                text(
                    "INSERT INTO std_stock_count_lines"
                    " (tenant_id, doc_no, business_date, batch_id,"
                    "  line_no, sku, counted_qty, posted_at)"
                    " VALUES (:t, 'SC-NEW', :d, :b, '1', 'SKU-A', 4, :count_at)"
                ),
                {"t": t, "d": today, "b": bid, "count_at": new_count_at},
            )
            db2.commit()
        verify_and_close_action(
            s,
            t,
            action_id=act_a.action_id,
            closed_by="boss-1",
            as_of_date=today,
            evidence={
                "doc_type": "stock_count",
                "erp_doc_nos": ["SC-NEW"],
                "verified_at": str(today),
            },
        )
        upsert_signal_event(
            s,
            t,
            dedup_key="p01-old-count",
            signal_code="sf_03",
            entity_type="warehouse",
            entity_id=f"INV-{snap_id}",
            severity="critical",
            title="负库重现",
            detail="再次异常",
        )
        rep = evaluate_shadow_run_acceptance_db(s, t, period=today.strftime("%Y-%m"))
        gate = next(g for g in rep.gates if g.gate_id == "gate_02_grade_a_closeout")
        assert gate.observed.startswith("0/1")
        assert "仍未关闭/积压 1 条" in gate.observed

        # P-02: baseline > 0 但基期漏报一天覆盖 -> order_count 与 active_store_count 均拒批
        sig_b = upsert_signal_event(
            s,
            t,
            dedup_key="p02-cov",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(cust),
            billing_customer_id=cust,
            severity="high",
            title="断单",
            detail="核查",
        )
        act_b = create_action_from_signal(
            s,
            t,
            signal_id=sig_b.signal_id,
            card_id="SC-05",
            selected_option="opt_order_and_ar_check",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=today,
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "customer_assignment_ready"},
        )
        # P-02: baseline > 0 但基期漏报一天覆盖 -> order_count 与 active_store_count 均拒批
        sig_b2 = upsert_signal_event(
            s,
            t,
            dedup_key="p02-cov-sku",
            signal_code="S5",
            entity_type="product",
            entity_id="SKU-A",
            severity="high",
            title="铺货扩店",
            detail="核查",
        )
        act_b2 = create_action_from_signal(
            s,
            t,
            signal_id=sig_b2.signal_id,
            card_id="SC-05",
            selected_option="opt_order_and_ar_check",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=today,
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "customer_assignment_ready"},
        )
        # 确保 cust 也有 2 单（再加 O-OBS3 给 cust），使 order_count(cust) 观测=2 > 基期=1
        s.commit()
        ts_6d = f"{(today - timedelta(days=6)).isoformat()}T00:00:00+08:00"
        seed.backdate_action(act_b.action_id, ts_6d)
        seed.backdate_action(act_b2.action_id, ts_6d)
        with seed.session() as db2:
            oid3 = int(
                db2.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status)"
                        " VALUES (:t, 'O-OBS3', :bd, now(), :c, :c, :b, 'confirmed')"
                        " RETURNING order_id"
                    ),
                    {"t": t, "bd": today, "c": cust, "b": bid},
                ).scalar_one()
            )
            db2.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '瓶', 1, 1000, '瓶', 1)"
                ),
                {"t": t, "o": oid3, "p": prod},
            )
            db2.commit()

    for target_act, mkey in (
        (act_b.action_id, "order_count"),
        (act_b2.action_id, "active_store_count"),
    ):
        with as_role(t, "boss-1", "boss") as s2, pytest.raises(ValueError, match="B 级核验失败"):
            verify_and_close_action(
                s2,
                t,
                action_id=target_act,
                closed_by="boss-1",
                as_of_date=today,
                evidence={"metric_key": mkey, "observation_window_days": 7},
            )


def test_p03_p07_p08_p10_radar_growth_backtest_and_scm_isolation(
    seed, as_role, app_engine
) -> None:
    """P-03 未来红冲截止、P-07 缺授信与派单归属、P-08 回测角色零未来泄露、P-10/R3 SCM 时序。"""
    t = seed.tenant_id
    day = date(2026, 12, 14)
    start = day - timedelta(days=41)
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wo53-p37810', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"p37810-{t}"},
            ).scalar_one()
        )
        wh = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        prod = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-CORE', '核心品', '饮料', 500) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cust_term = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '终端A', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cust_sub = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '二批B', 'sub_distributor') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cust_bt = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '回测终端', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # P-03 未来红冲 + R3/H02 同日库存=1 vs 未来=50 + P-10 同日订单=2 + 红冲=2
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available)"
                " VALUES (:t, :d1, :w, :p, 1, 0, 1), (:t, :d2, :w, :p, 50, 0, 50)"
            ),
            {"t": t, "d1": day, "d2": day + timedelta(days=1), "w": wh, "p": prod},
        )
        for dt_d, dn, c_id, qty in (
            (day - timedelta(days=22), "H1", cust_term, 1),
            (day - timedelta(days=17), "H2", cust_term, 1),
            (day - timedelta(days=12), "H3", cust_term, 1),
            (day - timedelta(days=7), "H4", cust_term, 1),
        ):
            oid_h = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status)"
                        " VALUES (:t, :dn, :bd, now(), :c, :c, :b, 'confirmed') RETURNING order_id"
                    ),
                    {"t": t, "dn": dn, "bd": dt_d, "c": c_id, "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '瓶', :q, 1000, '瓶', :q)"
                ),
                {"t": t, "o": oid_h, "p": prod, "q": qty},
            )
        oid_today = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'TODAY', :d, now(), :c, :c, :b, 'confirmed') RETURNING order_id"
                ),
                {"t": t, "d": day, "c": cust_term, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '瓶', 2, 1000, '瓶', 2)"
            ),
            {"t": t, "o": oid_today, "p": prod},
        )
        # 二批商 + 终端长期数据（供 P-08 验证未来红冲不改变折叠池角色/WMAPE）
        oid_sub = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'SUB-TRAIN', :d, now(), :c, :c, :b, 'confirmed')"
                    " RETURNING order_id"
                ),
                {"t": t, "d": start, "c": cust_sub, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '瓶', 28, 1000, '瓶', 28)"
            ),
            {"t": t, "o": oid_sub, "p": prod},
        )
        for j in range(4):
            pj = int(
                db.execute(
                    text(
                        "INSERT INTO std_products"
                        " (tenant_id, sku, name, base_category, unit_cost_cents)"
                        " VALUES (:t, :s, :n, '饮料', 500) RETURNING product_id"
                    ),
                    {"t": t, "s": f"SKU-Z{j}", "n": f"品{j}"},
                ).scalar_one()
            )
            for i in range(42):
                oi = int(
                    db.execute(
                        text(
                            "INSERT INTO std_sales_orders"
                            " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                            "  delivery_store_id, batch_id, order_status)"
                            " VALUES (:t, :dn, :bd, now(), :c, :c, :b, 'confirmed')"
                            " RETURNING order_id"
                        ),
                        {
                            "t": t,
                            "dn": f"C-{j}-{i}",
                            "bd": start + timedelta(days=i),
                            "c": cust_bt,
                            "b": bid,
                        },
                    ).scalar_one()
                )
                db.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty)"
                        " VALUES (:t, :o, :p, '瓶', 10, 1000, '瓶', 10)"
                    ),
                    {"t": t, "o": oi, "p": pj},
                )
        db.commit()

    # R3/H02: 未来 12-15 的 50 库存绝不能掩盖 12-14 的负缺口 -1
    with as_role(t, "scm-1", "scm") as s:
        gaps = detect_stock_commit_gaps(s, t, str(day))
        assert [g.gap for g in gaps] == [Decimal("-1")]

    # P-10: 加入 12-14 当日待审红冲不影响，确认红冲后缺口消除；加入 12-15 红冲不影响 12-14 雷达
    with seed.session() as db:
        for dn, rev_d, st, rev_tgt in (
            ("REV-PEND", day, "pending_confirmation", oid_today),
            ("REV-NEXT", day + timedelta(days=1), "confirmed", oid_today),
        ):
            ro = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status, is_reversal, original_doc_id)"
                        " VALUES (:t, :dn, :bd, now(), :c, :c, :b, :st, TRUE, :orig)"
                        " RETURNING order_id"
                    ),
                    {
                        "t": t,
                        "dn": dn,
                        "bd": rev_d,
                        "c": cust_term,
                        "b": bid,
                        "st": st,
                        "orig": rev_tgt,
                    },
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '瓶', 2, 1000, '瓶', 2)"
                ),
                {"t": t, "o": ro, "p": prod},
            )
        db.commit()
    with as_role(t, "scm-1", "scm") as s:
        assert [g.gap for g in detect_stock_commit_gaps(s, t, str(day))] == [Decimal("-1")]
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        assert len(compute_local_restock_due(s, t, day)) == 0
        assert len(compute_local_churn_alerts(s, t, day)) == 0
        assert len(compute_local_restock_due(s, t, day + timedelta(days=1))) == 1
    with seed.session() as db:
        ro_conf = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status, is_reversal, original_doc_id)"
                    " VALUES (:t, 'REV-CONF', :bd, now(), :c, :c, :b, 'confirmed', TRUE, :orig)"
                    " RETURNING order_id"
                ),
                {"t": t, "bd": day, "c": cust_term, "b": bid, "orig": oid_today},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '瓶', 2, 1000, '瓶', 2)"
            ),
            {"t": t, "o": ro_conf, "p": prod},
        )
        db.commit()
    with as_role(t, "scm-1", "scm") as s:
        assert detect_stock_commit_gaps(s, t, str(day)) == []

    # P-08: 在评估窗口加入二批商未来红冲，不得把二批商折叠池回测 WMAPE 变差
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        bt_before = run_erp_rolling_backtest_db(
            s, t, history_start=start, history_end=day, data_authenticity="simulated"
        )
    with seed.session() as db:
        r_sub = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status, is_reversal, original_doc_id)"
                    " VALUES (:t, 'SUB-REV', :d, now(), :c, :c, :b, 'confirmed', TRUE, :orig)"
                    " RETURNING order_id"
                ),
                {"t": t, "d": start + timedelta(days=34), "c": cust_sub, "b": bid, "orig": oid_sub},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '瓶', 28, 1000, '瓶', 28)"
            ),
            {"t": t, "o": r_sub, "p": prod},
        )
        db.commit()
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        bt_after = run_erp_rolling_backtest_db(
            s, t, history_start=start, history_end=day, data_authenticity="simulated"
        )
    assert bt_before.active_store_count == bt_after.active_store_count
    assert bt_before.strategy_by_id("channel_hot_rank_baseline").wmape == bt_after.strategy_by_id(
        "channel_hot_rank_baseline"
    ).wmape

    # P-07: 同行仅 1 次进货且缺授信上限 / 缺应收 -> 诚实待核 + 派给财务 + 止日闭区间
    with seed.session() as db:
        for idx in range(4):
            pc = int(
                db.execute(
                    text(
                        "INSERT INTO std_customers (tenant_id, name, customer_role)"
                        " VALUES (:t, :n, 'terminal') RETURNING customer_id"
                    ),
                    {"t": t, "n": f"同行店{idx}"},
                ).scalar_one()
            )
            po = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status)"
                        " VALUES (:t, :dn, '2026-11-10', now(), :c, :c, :b, 'confirmed')"
                        " RETURNING order_id"
                    ),
                    {"t": t, "dn": f"PEER-{idx}", "c": pc, "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '瓶', 5, 1000, '瓶', 5)"
                ),
                {"t": t, "o": po, "p": prod},
            )
        gap_c = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '空白店X', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        gap_o = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'GAP-1', '2026-11-12', now(), :c, :c, :b, 'confirmed')"
                    " RETURNING order_id"
                ),
                {"t": t, "c": gap_c, "b": bid},
            ).scalar_one()
        )
        p_other = int(
            db.execute(
                text(
                    "SELECT product_id FROM std_products"
                    " WHERE tenant_id = :t AND sku = 'SKU-Z1'"
                ),
                {"t": t},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '瓶', 5, 1000, '瓶', 5)"
            ),
            {"t": t, "o": gap_o, "p": p_other},
        )
        db.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:t, '2026-11-15', :c, 600000)"
            ),
            {"t": t, "c": gap_c},
        )
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available)"
                " VALUES (:t, '2026-11-20', :w, :p, 100, 0, 100)"
            ),
            {"t": t, "w": wh, "p": prod},
        )
        db.commit()

    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        gap_ck = str(
            s.scalar(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND customer_id = :c"
                ),
                {"t": t, "c": gap_c},
            )
        )
        rep_no_lim = diagnose_whitespace_from_db(
            s,
            t,
            case_id="p07-nolim",
            store_canonical_key=gap_ck,
            canonical_sku="SKU-CORE",
            window_start=date(2026, 11, 1),
            window_end=date(2026, 11, 30),
            role="boss",
            credit_limit_cents=None,
        )
        assert rep_no_lim.business_chain[2].state == "unknown_pending"
        assert "信用未见阻断" not in rep_no_lim.current_judgment.summary
        assert rep_no_lim.priority_action.owner_role == "finance"
        assert "2026-11-29" in rep_no_lim.current_judgment.summary

        # 无应收快照（ar=None）即使给定授信上限，也必须标记未知待核并派给财务
        no_ar_ck = str(
            s.scalar(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND name = '同行店0'"
                ),
                {"t": t},
            )
        )
        rep_no_ar = diagnose_whitespace_from_db(
            s,
            t,
            case_id="p07-noar",
            store_canonical_key=no_ar_ck,
            canonical_sku="SKU-Z1",
            window_start=date(2026, 11, 1),
            window_end=date(2026, 11, 30),
            role="boss",
            credit_limit_cents=500000,
        )
        assert rep_no_ar.business_chain[2].state == "unknown_pending"
        assert "信用未见阻断" not in rep_no_ar.current_judgment.summary
        assert rep_no_ar.priority_action.owner_role == "finance"

        rep_ok = diagnose_whitespace_from_db(
            s,
            t,
            case_id="p07-ok",
            store_canonical_key=gap_ck,
            canonical_sku="SKU-CORE",
            window_start=date(2026, 11, 1),
            window_end=date(2026, 11, 30),
            role="boss",
            credit_limit_cents=700000,
        )
        assert rep_ok.priority_action.action_kind == "pitch_portfolio_assortment"
        assert "稳定进货" not in rep_ok.current_judgment.summary
        assert "2026-11-29" in rep_ok.current_judgment.summary


def test_opus_wave_a_b_c_blocker_regressions(seed, as_role, tmp_path: Path, monkeypatch) -> None:
    """回归覆盖 Opus 5.5 复核拦出的 6 项核心边界与细节缺陷。"""
    t = seed.tenant_id

    # 1a) Wave B B1 (dealer_bundle 余量补批): on_hand=100, available=95, expiry=5 -> 95 可售
    partial_lot = dict(
        _I_BASE,
        quantity="100",
        available_quantity="95",
        total_value="900.00",
        expiry_date="2026-11-28",
        expiry_lots=json.dumps([{"expiry_date": "2026-11-28", "on_hand": "5"}]),
    )
    _pack_zhoupu(seed, tmp_path / "partial_lot", [_A_BASE], [partial_lot])
    with as_role(t, "fin-1", "finance") as s:
        proc = _proc_kpi(s, t)
        assert len(proc["stock_items"]) == 1
        assert Decimal(proc["stock_items"][0]["available"]) == Decimal("95")
        assert proc["stock_items"][0]["has_partial_expiry"] is True
        assert proc["kpi"]["expired_dead_stock_lots"] == 1
        assert float(proc["expired_dead_stock"]["total_qty"]) == 5.0

    # 1b) Wave B B1 (原始仅列过期批，available=95 含过期 5): 扣除 5 保留 90 可售且不误判整品过期
    t_raw_pl = f"{t}-plraw"
    with seed.session() as db, db.begin():
        wh_pl = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t_raw_pl},
            ).scalar_one()
        )
        p_pl = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-PL', '半批货', '饮', 900) RETURNING product_id"
                ),
                {"t": t_raw_pl},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available, expiry_lots)"
                " VALUES (:t, '2026-11-30', :w, :p, 95, 0, 95,"
                "  '[{\"expiry_date\": \"2026-11-28\", \"on_hand\": \"5\"}]'::jsonb)"
            ),
            {"t": t_raw_pl, "w": wh_pl, "p": p_pl},
        )
    with as_role(t_raw_pl, "fin-1", "finance") as s:
        proc_pl = _proc_kpi(s, t_raw_pl)
        assert len(proc_pl["stock_items"]) == 1
        assert Decimal(proc_pl["stock_items"][0]["available"]) == Decimal("90")
        assert proc_pl["stock_items"][0]["has_partial_expiry"] is True
        assert float(proc_pl["expired_dead_stock"]["total_qty"]) == 5.0

    # 2) Wave B N2 & N3: 同日未核成本正单+红冲不翻倍缺成本，0 数量赠品不误触发超退
    t_b = f"{t}-wb"
    with seed.session() as db:
        bid_b = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wb-n23', :h) RETURNING batch_id"
                ),
                {"t": t_b, "h": f"wb-n23-{t_b}"},
            ).scalar_one()
        )
        cust_b = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '净口店', 'terminal') RETURNING customer_id"
                ),
                {"t": t_b},
            ).scalar_one()
        )
        p_ok = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-OK', '正成本品', '酒') RETURNING product_id"
                ),
                {"t": t_b},
            ).scalar_one()
        )
        p_miss = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-MISS', '无成本品', '酒') RETURNING product_id"
                ),
                {"t": t_b},
            ).scalar_one()
        )
        # 正常单 + 未核成本正单及当月同额红冲
        o_ok = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'SO-OK', '2026-11-10', now(), :c, :c, :b, 'confirmed')"
                    " RETURNING order_id"
                ),
                {"t": t_b, "c": cust_b, "b": bid_b},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                " VALUES (:t, :o, :p, '瓶', 5, 1000, '瓶', 5, 3000)"
            ),
            {"t": t_b, "o": o_ok, "p": p_ok},
        )
        o_miss = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'SO-M1', '2026-11-11', now(), :c, :c, :b, 'confirmed')"
                    " RETURNING order_id"
                ),
                {"t": t_b, "c": cust_b, "b": bid_b},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                " VALUES (:t, :o, :p, '瓶', 2, 1000, '瓶', 2, NULL)"
            ),
            {"t": t_b, "o": o_miss, "p": p_miss},
        )
        o_mrev = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status, is_reversal, original_doc_id)"
                    " VALUES (:t, 'SO-M1-REV', '2026-11-12', now(), :c, :c, :b,"
                    "  'confirmed', TRUE, :orig) RETURNING order_id"
                ),
                {"t": t_b, "c": cust_b, "b": bid_b, "orig": o_miss},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                " VALUES (:t, :o, :p, '瓶', 2, 1000, '瓶', 2, NULL)"
            ),
            {"t": t_b, "o": o_mrev, "p": p_miss},
        )
        # 零基础数量行（base_qty=0）配退货不得进 over_ret_lines
        o_zero = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'SO-Z0', '2026-11-12', now(), :c, :c, :b, 'confirmed')"
                    " RETURNING order_id"
                ),
                {"t": f"{t}-n3", "c": int(
                    db.execute(
                        text(
                            "INSERT INTO std_customers (tenant_id, name, customer_role)"
                            " VALUES (:t, '零赠品店', 'terminal') RETURNING customer_id"
                        ),
                        {"t": f"{t}-n3"},
                    ).scalar_one()
                ), "b": int(
                    db.execute(
                        text(
                            "INSERT INTO sync_batches"
                            " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                            " VALUES (:t, now(), 'wb-n3', :h) RETURNING batch_id"
                        ),
                        {"t": f"{t}-n3", "h": f"wb-n3-{t}"},
                    ).scalar_one()
                )},
            ).scalar_one()
        )
        p_n3 = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-N3', '赠品对照', '酒') RETURNING product_id"
                ),
                {"t": f"{t}-n3"},
            ).scalar_one()
        )
        b_n3 = int(
            db.scalar(
                text("SELECT batch_id FROM std_sales_orders WHERE order_id = :o"), {"o": o_zero}
            )
        )
        c_n3 = int(
            db.scalar(
                text("SELECT billing_customer_id FROM std_sales_orders WHERE order_id = :o"),
                {"o": o_zero},
            )
        )
        sol_z = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty,"
                    "  is_free_gift, cost_amount_cents)"
                    " VALUES (:t, :o, :p, '瓶', 1, 0, '瓶', 0, TRUE, 0) RETURNING line_id"
                ),
                {"t": f"{t}-n3", "o": o_zero, "p": p_n3},
            ).scalar_one()
        )
        r_zero = int(
            db.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  batch_id, return_status)"
                    " VALUES (:t, 'RE-Z0', '2026-11-13', now(), :c, :b, 'confirmed')"
                    " RETURNING return_id"
                ),
                {"t": f"{t}-n3", "c": c_n3, "b": b_n3},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, product_id, source_order_id, source_line_id,"
                "  trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :r, :p, :so, :sol, '瓶', 1, 0, '瓶', 1)"
            ),
            {"t": f"{t}-n3", "r": r_zero, "p": p_n3, "so": o_zero, "sol": sol_z},
        )
        for day_n in range(10, 14):
            db.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " VALUES (:t, :b, 'returns', :d, 'complete', 'test')"
                ),
                {"t": t_b, "b": bid_b, "d": f"2026-11-{day_n:02d}"},
            )
        db.commit()

    with as_role(f"{t}-n3", "fin-1", "finance") as s_n3:
        over_cnt = int(
            s_n3.scalar(
                text(f"SELECT COUNT(*) FROM {over_returned_source_lines_sql(pe_param=None)} ov"),
                {"t": f"{t}-n3"},
            )
            or 0
        )
        assert over_cnt == 0

    with as_role(t_b, "boss-1", "boss") as s:
        v_b = ViewerContext(t_b, "boss-1", "boss", False)
        upsert_brand_plan(
            s,
            v_b,
            BrandPlanUpsertRequest(
                period="2026-11",
                brand_key="cat:酒",
                brand_display="酒",
                target_basis="net_sales",
                target_amount_cents=10000,
                std_front_gm_bps=4000,
                std_source="boss_confirmed",
                owner_name="老板",
                note="",
            ),
        )
        tp_b = query_target_profit_overview(
            s,
            v_b,
            classify_target_period(
                period_start="2026-11-01",
                period_end="2026-12-01",
                as_of_date="2026-11-30",
                today_sh=date(2026, 11, 30),
            ),
        )
        row_b = next(r for r in tp_b.brands if r.brand_key == "cat:酒")
        assert row_b.cost_coverage_status == "full"
        assert row_b.front_gp1_cents == 2000

    # 3) Wave A B1: 抓取窗口 [start, end] 含零单周末时自动产出完整日覆盖，支撑 B 级核验闭环
    rng_dir = tmp_path / "dense_cov"
    rng_dir.mkdir(parents=True, exist_ok=True)
    d_today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    d_base = d_today - timedelta(days=9)
    d_obs = d_today - timedelta(days=1)
    rng_rows = [
        dict(_A_BASE, orderId="DC-B1", orderDate=d_base.isoformat()),
        dict(_A_BASE, orderId="DC-O1", orderDate=d_obs.isoformat()),
        dict(_A_BASE, orderId="DC-O2", orderDate=d_today.isoformat()),
    ]
    _ZP["write_csv_with_header"](
        rng_dir / "sales.csv",
        _ZP["normalize_sales_rows"](rng_rows, {}, {}, ""),
        _ZP["SALES_COLUMNS"],
    )
    _ZP["write_csv_with_header"](rng_dir / "inventory.csv", [], _ZP["INVENTORY_COLUMNS"])
    _ZP["write_csv_with_header"](rng_dir / "stores.csv", [], _ZP["STORES_COLUMNS"])
    t_cov = f"{t}-dc"
    conv_dense = build_standard_package_from_dealer_bundle(
        rng_dir,
        tenant_id=t_cov,
        source_system="zhoupu",
        export_date_range=((d_today - timedelta(days=13)).isoformat(), d_today.isoformat()),
    )
    with seed.session() as db, db.begin():
        import_package(db, conv_dense.package)
    with as_role(t_cov, "boss-1", "boss") as s:
        cust_dc = int(
            s.scalar(
                text("SELECT customer_id FROM std_customers WHERE tenant_id = :t"), {"t": t_cov}
            )
        )
        sig_dc = upsert_signal_event(
            s,
            t_cov,
            dedup_key="dc-cov",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(cust_dc),
            billing_customer_id=cust_dc,
            severity="high",
            title="补单核验",
            detail="跨周末",
        )
        act_dc = create_action_from_signal(
            s,
            t_cov,
            signal_id=sig_dc.signal_id,
            card_id="SC-05",
            selected_option="opt_order_and_ar_check",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=d_today,
            as_of_date=d_today,
            unlocked_capability_bits={"net_sales_ready", "customer_assignment_ready"},
        )
        s.commit()
    seed.backdate_action(
        act_dc.action_id,
        f"{(d_today - timedelta(days=6)).isoformat()}T00:00:00+08:00",
        tenant_id=t_cov,
    )
    with as_role(t_cov, "boss-1", "boss") as s:
        closed_dc = verify_and_close_action(
            s,
            t_cov,
            action_id=act_dc.action_id,
            closed_by="boss-1",
            as_of_date=d_today,
            evidence={"metric_key": "order_count", "observation_window_days": 7},
        )
        assert closed_dc.action.status == "verified_closed"

    # 4) Wave A B2 + Wave C B2: 合成 posted_at 早于快照但盘点 synced_at 晚于快照可核销
    t_ac = f"{t}-ac"
    today_01 = datetime.combine(
        d_today, datetime.min.time(), ZoneInfo("Asia/Shanghai")
    ) + timedelta(hours=1)
    today_02 = today_01 + timedelta(hours=1)
    today_09 = today_01 + timedelta(hours=8)
    with seed.session() as db, db.begin():
        b_ac = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, :c, 'ac-b2', :h) RETURNING batch_id"
                ),
                {"t": t_ac, "c": today_09, "h": f"acb2-{t_ac}"},
            ).scalar_one()
        )
        wh_ac = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t_ac},
            ).scalar_one()
        )
        pr_ac = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-NS', '夜品', '饮') RETURNING product_id"
                ),
                {"t": t_ac},
            ).scalar_one()
        )
        sn_ac = int(
            db.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id,"
                    "  on_hand, allocated, available, synced_at)"
                    " VALUES (:t, :d, :w, :p, 5, 0, 5, :ts) RETURNING snapshot_id"
                ),
                {"t": t_ac, "d": d_today, "w": wh_ac, "p": pr_ac, "ts": today_02},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_stock_counts"
                " (tenant_id, doc_no, business_date, batch_id,"
                "  warehouse_name, posted_at, synced_at)"
                " VALUES (:t, 'SC-NIGHT', :d, :b, '主仓', :pa, :sa)"
            ),
            {"t": t_ac, "d": d_today, "b": b_ac, "pa": today_01, "sa": today_09},
        )
        db.execute(
            text(
                "INSERT INTO std_stock_count_lines"
                " (tenant_id, doc_no, business_date, batch_id,"
                "  line_no, sku, counted_qty, posted_at)"
                " VALUES (:t, 'SC-NIGHT', :d, :b, '1', 'SKU-NS', 5, :pa)"
            ),
            {"t": t_ac, "d": d_today, "b": b_ac, "pa": today_01},
        )
    with as_role(t_ac, "boss-1", "boss") as s:
        sig_n = upsert_signal_event(
            s,
            t_ac,
            dedup_key="night-sync",
            signal_code="sf_03",
            entity_type="warehouse",
            entity_id=f"INV-{sn_ac}",
            severity="critical",
            title="夜盘负库",
            detail="隔夜回补",
        )
        act_n = create_action_from_signal(
            s,
            t_ac,
            signal_id=sig_n.signal_id,
            card_id="SC-09",
            selected_option="opt_spot_inventory_count",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=d_today,
            as_of_date=d_today,
        )
        res_n = verify_and_close_action(
            s,
            t_ac,
            action_id=act_n.action_id,
            closed_by="boss-1",
            as_of_date=d_today,
            evidence={
                "doc_type": "stock_count",
                "erp_doc_nos": ["SC-NIGHT"],
                "verified_at": str(d_today),
            },
        )
        assert res_n.action.status == "verified_closed"

        # 上期已关闭 A 级行动若信号重开，在下一月度核算时分母必同步纳入且仍未关闭计数一致
        upsert_signal_event(
            s,
            t_ac,
            dedup_key="night-sync",
            signal_code="sf_03",
            entity_type="warehouse",
            entity_id=f"INV-{sn_ac}",
            severity="critical",
            title="夜盘负库重开",
            detail="跨期重开校验",
        )
        next_period = (d_today.replace(day=1) + timedelta(days=32)).strftime("%Y-%m")
        rep_g2 = evaluate_shadow_run_acceptance_db(s, t_ac, period=next_period)
        g2 = next(g for g in rep_g2.gates if g.gate_id == "gate_02_grade_a_closeout")
        assert g2.observed.startswith("0/1")
        assert "仍未关闭/积压 1 条" in g2.observed

    # 5) Wave C B1: 常见全盘/排行/渠道口语问句绝不被未命中实体拦截器误拒
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo53-r2-test-00000000000000000")
    with seed.session() as s, s.begin():
        seed_demo(s)
    ai_advisor.reset_advisor_rate_limits()
    ordinary_questions = [
        "有哪些门店近期没下单",
        "销量下滑的门店有哪些",
        "近期新开门店的销售情况",
        "社区便利店渠道的净销售额",
        "商品里卖得最好的是什么",
        "产品中哪个毛利最高",
        "查一下公司的净销售额",
        "看看团队的毛利",
        "帮我看看渠道的销量",
        "超市的毛利",
        "社区便利店的库存",
        "批发部的库存",
    ]
    with TestClient(create_app()) as client:
        for q_txt in ordinary_questions:
            ai_advisor.reset_advisor_rate_limits()
            resp = client.post(
                "/api/workbench/advisor/chat",
                params={
                    "demo": 1,
                    "period_start": "2026-09-01",
                    "period_end": "2026-10-01",
                    "as_of_date": "2026-09-30",
                },
                headers={"X-SMB-CSRF": "1"},
                json={"message": q_txt, "advisor_channel": "local", "allow_llm_polish": False},
            )
            assert resp.status_code == 200, (q_txt, resp.text)
            payload = resp.json()
            assert "未在当前账本中找到" not in payload["reply"], (q_txt, payload["reply"])

        for rep_q, want_substr in (
            ("林青的销量怎么样", "林青"),
            ("业务员张三的销量怎么样", "未在当前账套业务员名单中找到「张三」"),
        ):
            ai_advisor.reset_advisor_rate_limits()
            resp_rep = client.post(
                "/api/workbench/advisor/chat",
                params={
                    "demo": 1,
                    "period_start": "2026-09-01",
                    "period_end": "2026-10-01",
                    "as_of_date": "2026-09-30",
                },
                headers={"X-SMB-CSRF": "1"},
                json={"message": rep_q, "advisor_channel": "local", "allow_llm_polish": False},
            )
            assert resp_rep.status_code == 200, (rep_q, resp_rep.text)
            rep_payload = resp_rep.json()
            assert rep_payload["intent"] == "efficiency", (rep_q, rep_payload)
            assert want_substr in rep_payload["reply"], (rep_q, rep_payload["reply"])
