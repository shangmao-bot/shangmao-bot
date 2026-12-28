"""同号跨账套、跨月退货、退赠、无来源的成本回查契约。"""

from decimal import Decimal

import pytest
from sqlalchemy import text

from shangmao.api.cockpit_queries_core import CockpitFilters, _filtered_sales_base_sql
from shangmao.auth.viewer import ViewerContext
from tests.contract.test_zk1_finance import _seed_s6_finance_ledger

pytestmark = pytest.mark.contract


def test_return_cost_uses_only_visible_source_line_and_preserves_unmatched(seed, as_role):
    tid = seed.tenant_id
    with seed.session() as db, db.begin():
        home = _seed_s6_finance_ledger(db, tid)
        away = _seed_s6_finance_ledger(db, tid + "-other")
        db.execute(
            text(
                "UPDATE std_sales_orders SET business_date='2026-08-31' WHERE order_id IN (:a,:b)"
            ),
            {"a": home["oid_sl"], "b": away["oid_sl"]},
        )
        db.execute(
            text("UPDATE std_sales_order_lines SET cost_amount_cents=99000 WHERE line_id=:id"),
            {"id": away["line_sl"]},
        )
        gift = db.scalar(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id,order_id,product_id,trade_unit,trade_qty,trade_unit_price_cents,"
                " base_unit,base_qty,cost_amount_cents,is_free_gift)"
                " VALUES (:t,:o,:p,'箱',4,0,'箱',4,1201,true) RETURNING line_id"
            ),
            {"t": tid, "o": home["oid_sl"], "p": home["p_tea"]},
        )
        db.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id,return_id,product_id,trade_unit,trade_qty,trade_unit_price_cents,"
                " base_unit,base_qty,is_free_gift,source_line_id)"
                " SELECT :t,r.return_id,:p,'箱',v.qty,v.price,'箱',v.qty,v.gift,v.source"
                " FROM std_returns r CROSS JOIN (VALUES"
                " (2,0,true,:gift),(1,900,false,NULL),(1,1200,false,:other)"
                " ) AS v(qty,price,gift,source)"
                " WHERE r.tenant_id=:t AND r.doc_no='RT-S6-SL09'"
            ),
            {"t": tid, "p": home["p_tea"], "gift": gift, "other": away["line_sl"]},
        )

    filters = CockpitFilters("2026-09-01", "2026-10-01", "2026-09-30")
    statement = (
        " SELECT kind,net_amount,cost_amount,missing_cost_flag FROM filtered_lines"
        " WHERE kind IN ('return','gift_return') ORDER BY net_amount"
    )
    with as_role(tid, "boss-1", "boss") as db:
        sql, params = _filtered_sales_base_sql(
            ViewerContext(tid, "boss-1", "boss", False), filters, include_cost=True
        )
        assert db.execute(text(sql + statement), params).all() == [
            ("return", -10000, -8000, 0),
            ("return", -1200, None, 1),
            ("return", -900, None, 1),
            ("gift_return", 0, Decimal("-600.5"), 0),
        ]

    with as_role(tid, "rep-a", "sales") as db:
        sql, params = _filtered_sales_base_sql(ViewerContext(tid, "rep-a", "sales", False), filters)
        assert db.execute(text(sql + statement), params).all() == [
            ("return", -10000, None, 0),
            ("return", -1200, None, 0),
            ("return", -900, None, 0),
        ]
