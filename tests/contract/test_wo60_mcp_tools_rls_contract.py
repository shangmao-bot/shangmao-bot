"""WO-60 Track A：7 个新工具的真实 PostgreSQL RLS、口径与角色隔离合约。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from shangmao.api.cockpit_auth import (
    ViewerContext,
    contains_sensitive_keys,
    contains_sensitive_sales_keys,
)
from shangmao.mcp_server.tools import ShangmaoMcpToolset

pytestmark = pytest.mark.contract

_PERIOD = {"period_start": "2026-12-01", "period_end": "2026-12-19"}


def _viewer(tenant_id: str, role: str) -> ViewerContext:
    user_id = "张三" if role == "sales" else f"{role}-wo60"
    return ViewerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        role=role,
        is_demo=False,
        auth_method="api_token",
        read_only_token=True,
    )


def _toolset(tenant_id: str, role: str, config_dir: Path) -> ShangmaoMcpToolset:
    return ShangmaoMcpToolset(lambda: _viewer(tenant_id, role), config_dir=config_dir)


def _insert_order(
    session: Any,
    tenant_id: str,
    batch_id: int,
    customer_id: int,
    doc_no: str,
    business_date: str,
    route_name: str,
    *,
    status: str = "confirmed",
) -> int:
    return int(
        session.execute(
            text(
                """
                INSERT INTO std_sales_orders
                  (tenant_id, doc_no, business_date, posted_at, billing_customer_id,
                   delivery_store_id, route_name, batch_id, order_status)
                VALUES (:t, :doc, :bdate, now(), :cid, :cid, :route, :bid, :status)
                RETURNING order_id
                """
            ),
            {
                "t": tenant_id,
                "doc": doc_no,
                "bdate": business_date,
                "cid": customer_id,
                "route": route_name,
                "bid": batch_id,
                "status": status,
            },
        ).scalar_one()
    )


def _insert_sales_line(
    session: Any,
    tenant_id: str,
    order_id: int,
    product_id: int,
    qty: int,
    price_cents: int,
    cost_cents: int | None,
) -> int:
    return int(
        session.execute(
            text(
                """
                INSERT INTO std_sales_order_lines
                  (tenant_id, order_id, product_id, trade_unit, trade_qty,
                   trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)
                VALUES (:t, :oid, :pid, '罐', :qty, :price, '罐', :qty, :cost, FALSE)
                RETURNING line_id
                """
            ),
            {
                "t": tenant_id,
                "oid": order_id,
                "pid": product_id,
                "qty": qty,
                "price": price_cents,
                "cost": cost_cents,
            },
        ).scalar_one()
    )


def _seed_wo60(seed: Any) -> str:
    tenant_id = str(seed.tenant_id)
    with seed.session() as session, session.begin():
        batch_id = int(
            session.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wo60-contract', :hash) RETURNING batch_id"
                ),
                {"t": tenant_id, "hash": f"wo60-{tenant_id}"},
            ).scalar_one()
        )
        customer_a = int(
            session.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'STORE-A', '昆明测试超市', 'terminal') RETURNING customer_id"
                ),
                {"t": tenant_id},
            ).scalar_one()
        )
        customer_b = int(
            session.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'STORE-B', '桥西超市', 'terminal') RETURNING customer_id"
                ),
                {"t": tenant_id},
            ).scalar_one()
        )
        session.execute(
            text(
                """
                INSERT INTO std_assignments
                  (tenant_id, customer_id, rep_user_id, valid_from,
                   assignment_source, import_batch_id)
                VALUES (:t, :ca, '张三', '2026-01-01', 'erp_master', :bid),
                       (:t, :cb, '李四', '2026-01-01', 'erp_master', :bid)
                """
            ),
            {"t": tenant_id, "ca": customer_a, "cb": customer_b, "bid": batch_id},
        )
        product_ids: dict[str, int] = {}
        for sku, name, category in (
            ("WLJ-01", "王老吉凉茶 20*310mL", "饮料"),
            ("HL-01", "好来牙膏 120g", "其他"),
            ("DISCOUNT", "期初折扣商品", "其他"),
        ):
            product_ids[sku] = int(
                session.execute(
                    text(
                        "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                        " VALUES (:t, :sku, :name, :cat) RETURNING product_id"
                    ),
                    {"t": tenant_id, "sku": sku, "name": name, "cat": category},
                ).scalar_one()
            )
        order_a_dec = _insert_order(
            session, tenant_id, batch_id, customer_a, "SO-A-DEC", "2026-12-10", "昆明"
        )
        order_b_dec = _insert_order(
            session, tenant_id, batch_id, customer_b, "SO-B-DEC", "2026-12-10", "西线"
        )
        order_a_nov = _insert_order(
            session, tenant_id, batch_id, customer_a, "SO-A-NOV", "2026-11-10", "昆明"
        )
        order_b_nov = _insert_order(
            session, tenant_id, batch_id, customer_b, "SO-B-NOV", "2026-11-05", "西线"
        )
        cancelled = _insert_order(
            session,
            tenant_id,
            batch_id,
            customer_a,
            "SO-CANCELLED",
            "2026-12-11",
            "昆明",
            status="cancelled",
        )
        line_a_dec = _insert_sales_line(
            session, tenant_id, order_a_dec, product_ids["WLJ-01"], 10, 250, 300
        )
        _insert_sales_line(session, tenant_id, order_a_dec, product_ids["HL-01"], 1, 1000, None)
        _insert_sales_line(session, tenant_id, order_b_dec, product_ids["HL-01"], 2, 2000, 1500)
        _insert_sales_line(session, tenant_id, order_a_nov, product_ids["WLJ-01"], 10, 500, 300)
        _insert_sales_line(session, tenant_id, order_b_nov, product_ids["HL-01"], 1, 1800, 1500)
        _insert_sales_line(session, tenant_id, cancelled, product_ids["WLJ-01"], 999, 900, 100)

        for doc_no, business_date, status in (
            ("RET-CONFIRMED", "2026-12-12", "confirmed"),
            ("RET-REJECTED", "2026-12-13", "rejected"),
        ):
            return_id = int(
                session.execute(
                    text(
                        """
                        INSERT INTO std_returns
                          (tenant_id, doc_no, business_date, posted_at, customer_id,
                           batch_id, return_status)
                        VALUES (:t, :doc, :bdate, now(), :cid, :bid, :status)
                        RETURNING return_id
                        """
                    ),
                    {
                        "t": tenant_id,
                        "doc": doc_no,
                        "bdate": business_date,
                        "cid": customer_a,
                        "bid": batch_id,
                        "status": status,
                    },
                ).scalar_one()
            )
            if status == "confirmed":
                session.execute(
                    text(
                        """
                        INSERT INTO std_return_lines
                          (tenant_id, return_id, product_id, trade_unit, trade_qty,
                           trade_unit_price_cents, base_unit, base_qty, source_line_id)
                        VALUES (:t, :rid, :p1, '罐', 2, 250, '罐', 2, :source),
                               (:t, :rid, :p2, '项', 1, 100, '项', 1, NULL)
                        """
                    ),
                    {
                        "t": tenant_id,
                        "rid": return_id,
                        "p1": product_ids["WLJ-01"],
                        "p2": product_ids["DISCOUNT"],
                        "source": line_a_dec,
                    },
                )
            else:
                session.execute(
                    text(
                        """
                        INSERT INTO std_return_lines
                          (tenant_id, return_id, product_id, trade_unit, trade_qty,
                           trade_unit_price_cents, base_unit, base_qty)
                        VALUES (:t, :rid, :pid, '罐', 999, 9999, '罐', 999)
                        """
                    ),
                    {"t": tenant_id, "rid": return_id, "pid": product_ids["WLJ-01"]},
                )
        session.execute(
            text(
                """
                INSERT INTO sync_batch_coverage
                  (tenant_id, batch_id, domain, business_date, status, reason)
                SELECT :t, :bid, domain, day::date, 'complete', 'wo60 synthetic full coverage'
                FROM (VALUES ('sales_lines'), ('returns')) AS domains(domain)
                CROSS JOIN generate_series('2026-11-01'::date, '2026-12-31'::date, '1 day') day
                """
            ),
            {"t": tenant_id, "bid": batch_id},
        )
        warehouse_id = int(
            session.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type)"
                    " VALUES (:t, '主仓', 'main') RETURNING warehouse_id"
                ),
                {"t": tenant_id},
            ).scalar_one()
        )
        for sku, expiry in (("WLJ-01", None), ("HL-01", "2027-02-01")):
            session.execute(
                text(
                    """
                    INSERT INTO std_inventory_snapshots
                      (tenant_id, snapshot_date, warehouse_id, product_id,
                       on_hand, available, expiry_date)
                    VALUES (:t, '2026-12-18', :wid, :pid, 100, 100, :expiry)
                    """
                ),
                {
                    "t": tenant_id,
                    "wid": warehouse_id,
                    "pid": product_ids[sku],
                    "expiry": expiry,
                },
            )
        damaged_warehouse_id = int(
            session.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '残次仓', 'damaged', FALSE) RETURNING warehouse_id"
                ),
                {"t": tenant_id},
            ).scalar_one()
        )
        session.execute(
            text(
                """
                INSERT INTO std_inventory_snapshots
                  (tenant_id, snapshot_date, warehouse_id, product_id,
                   on_hand, available, expiry_date)
                VALUES
                  (:t, '2026-12-18', :main_wid, :discount_pid, 0, 0, NULL),
                  (:t, '2026-12-18', :damaged_wid, :hl_pid, 5, 5, NULL)
                """
            ),
            {
                "t": tenant_id,
                "main_wid": warehouse_id,
                "damaged_wid": damaged_warehouse_id,
                "discount_pid": product_ids["DISCOUNT"],
                "hl_pid": product_ids["HL-01"],
            },
        )
        for customer_id, balance in ((customer_a, 5000), (customer_b, 9000)):
            session.execute(
                text(
                    """
                    INSERT INTO std_ar_snapshots
                      (tenant_id, snapshot_date, customer_id, balance_cents, snapshot_scope)
                    VALUES (:t, '2026-12-18', :cid, :balance, 'full')
                    """
                ),
                {"t": tenant_id, "cid": customer_id, "balance": balance},
            )
        session.execute(
            text(
                """
                INSERT INTO std_payments
                  (tenant_id, doc_no, business_date, posted_at, customer_id, amount_cents, batch_id)
                VALUES (:t, 'PAY-A', '2026-12-12', now(), :cid, 1000, :bid)
                """
            ),
            {"t": tenant_id, "cid": customer_a, "bid": batch_id},
        )
    return tenant_id


def test_boss_all_new_tools_and_two_enhancements(seed: Any, tmp_path: Path) -> None:
    tenant_id = _seed_wo60(seed)
    tools = _toolset(tenant_id, "boss", tmp_path)

    brands = tools.search_entities(query="王老吉")["data"]["brands"]
    assert brands == [
        {
            "brand_keyword": "王老吉",
            "sku_count": 1,
            "sample_skus": ["WLJ-01"],
            "sample_names": ["王老吉凉茶 20*310mL"],
        }
    ]
    ambiguous = tools.search_entities(query="昆明")["data"]
    assert ambiguous["regions"][0]["route_name"] == "昆明"
    assert ambiguous["customers"][0]["is_low_confidence"] is True
    assert ambiguous["ambiguity_notes"]

    returns_response = tools.get_returns_analysis(**_PERIOD, group_by="both")
    assert {"tool", "role", "tenant_id", "null_semantics", "data"} <= set(returns_response)
    assert "summary" not in returns_response
    returns = returns_response["data"]
    assert returns["summary"]["returns_cents"] == 600
    assert returns["summary"]["return_coverage_status"] == "complete"
    assert returns["top_return_products"][0]["sku"] == "WLJ-01"
    discount = next(row for row in returns["top_return_products"] if row["sku"] == "DISCOUNT")
    assert discount["is_discount_adjustment"] is True
    assert returns["top_return_customers"][0]["customer_name"] == "昆明测试超市"
    assert returns["sample_return_doc_refs"][0]["doc_ref"] == "return:RET-CONFIRMED"

    profit = tools.get_profit_and_loss_ranking(**_PERIOD, sort_by="inversion_alerts")["data"]
    assert profit["summary"]["cost_coverage_status"] == "partial", profit
    assert profit["summary"]["covered_cost_rows"] > 0
    assert profit["summary"]["missing_cost_rows"] > 0
    assert profit["items"]
    assert {
        "gross_sales_cents",
        "returns_cents",
        "net_sales_cents",
        "gross_profit_one_cents",
        "gross_margin_one_pct",
        "missing_cost_rows",
    } <= set(profit["items"][0])
    assert profit["inversion_items"][0]["doc_no"] == "SO-A-DEC"
    assert profit["inversion_items"][0]["unit_price_cents"] == 250
    assert profit["inversion_items"][0]["unit_cost_cents"] == 300

    ar = tools.get_ar_and_fee_summary(**_PERIOD)["data"]
    assert ar["ar_summary"]["ar_balance_cents"] == 14000
    assert ar["ar_summary"]["aging_coverage_status"] == "pending"
    assert ar["ar_summary"]["allocation_coverage_status"] == "pending"
    assert ar["top_debtors"][0]["customer_name"] == "桥西超市"
    assert ar["top_debtors"][0]["balance_cents"] == 9000
    assert ar["fee_summary"]["total_fee_cents"] is None

    reps = tools.get_sales_rep_performance(**_PERIOD)["data"]
    assert {row["rep_name"] for row in reps["rep_items"]} == {"张三", "李四"}
    assert reps["team_summary"]["active_rep_count"] == 2

    compared = tools.compare_periods_or_entities(mode="period_mom", **_PERIOD)["data"]
    assert compared["right_metrics"]["period_start"] == "2026-11-01"
    assert compared["right_metrics"]["period_end"] == "2026-12-01"
    assert compared["right_mtd_metrics"]["period_start"] == "2026-11-01"
    assert compared["right_mtd_metrics"]["period_end"] == "2026-11-19"
    assert compared["left_metrics"]["net_sales_cents"] == 6900
    assert compared["right_mtd_metrics"]["net_sales_cents"] == 6800
    assert compared["deltas"]["net_sales_diff_cents"] == 100
    region_compare = tools.compare_periods_or_entities(
        mode="region", left="昆明", right="西线", **_PERIOD
    )["data"]
    assert region_compare["left_metrics"]["order_count"] == 1
    assert region_compare["right_metrics"]["order_count"] == 1

    audit = tools.get_data_completeness_audit(**_PERIOD)["data"]
    assert audit["sync_span"]["confirmed_orders"] == 4
    assert audit["sync_span"]["confirmed_returns"] == 1
    assert audit["period_coverage"]["cost_coverage_status"] == "partial"
    assert audit["inventory_expiry_coverage"]["total_rows"] == 4
    assert audit["inventory_expiry_coverage"]["in_stock_rows"] == 3
    assert audit["inventory_expiry_coverage"]["zero_or_neg_stock_rows"] == 1
    assert audit["inventory_expiry_coverage"]["missing_expiry_rows"] == 2
    assert audit["inventory_expiry_coverage"]["sellable_in_stock_missing_rows"] == 1
    assert audit["inventory_expiry_coverage"]["unsellable_in_stock_rows"] == 1
    assert audit["inventory_expiry_coverage"]["missing_cost_rows"] == 3
    assert audit["ar_ap_coverage"]["ar_aging_coverage_status"] == "pending"
    assert audit["pending_reasons"]

    products = tools.get_top_products_and_customers(**_PERIOD)
    net_values = [row["net_sales_cents"] for row in products["top_products_by_net_sales"]]
    assert net_values == sorted(net_values, reverse=True)
    assert products["slow_moving_products"]


def test_sales_rls_and_all_roles_sensitive_field_sweep(seed: Any, tmp_path: Path) -> None:
    tenant_id = _seed_wo60(seed)
    sales = _toolset(tenant_id, "sales", tmp_path)

    customers = sales.search_entities(query="超市")["data"]["customers"]
    assert {row["name"] for row in customers} == {"昆明测试超市"}
    returns = sales.get_returns_analysis(**_PERIOD)["data"]
    assert returns["summary"]["returns_cents"] == 600
    assert {row["customer_name"] for row in returns["top_return_customers"]} == {"昆明测试超市"}
    assert contains_sensitive_sales_keys(returns) == []
    blocked = sales.get_returns_analysis(**_PERIOD, dim_node="西线")["data"]
    assert blocked["scope"]["matched"] is False
    assert blocked["summary"]["gross_sales_cents"] is None
    assert blocked["summary"]["returns_cents"] is None
    assert blocked["summary"]["net_sales_cents"] is None
    assert "未命中该线路订单或当前岗位无权查看" in blocked["disclosure"]

    reps = sales.get_sales_rep_performance(**_PERIOD)["data"]
    assert {row["rep_name"] for row in reps["rep_items"]} == {"张三"}
    assert reps["rep_items"][0]["rank"] is None
    assert reps["scope"] == "self"
    assert reps["team_summary"]["scope"] == "self"
    assert contains_sensitive_sales_keys(reps) == []

    inventory = sales.get_inventory_and_expiry_alerts(as_of_date="2026-12-18")
    assert inventory["expiry_coverage"]["total_rows"] == 4
    assert inventory["expiry_coverage"]["in_stock_rows"] == 3
    assert inventory["expiry_coverage"]["missing_expiry_rows"] == 2
    assert inventory["expiry_coverage"]["sellable_in_stock_missing_rows"] == 1
    assert inventory["expiry_coverage"]["status"] == "partial"
    assert "严禁报 0 批" in inventory["expiry_coverage"]["note"]
    assert contains_sensitive_sales_keys(inventory) == []

    ops = _toolset(tenant_id, "ops", tmp_path)
    compared = ops.compare_periods_or_entities(mode="period_mom", **_PERIOD)["data"]
    assert contains_sensitive_keys(compared, "ops") == []
    assert "gross_profit_one_cents" not in compared["left_metrics"]
    audit = ops.get_data_completeness_audit(**_PERIOD)["data"]
    assert contains_sensitive_keys(audit, "ops") == []
    assert audit["ar_ap_coverage"] == {}

    for role in ("ops", "sales"):
        denied = _toolset(tenant_id, role, tmp_path)
        with pytest.raises(PermissionError, match="403"):
            denied.get_profit_and_loss_ranking(**_PERIOD)
        with pytest.raises(PermissionError, match="403"):
            denied.get_ar_and_fee_summary(**_PERIOD)


def test_keyword_scope_with_unallocated_header_return_is_pending_not_zero(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_wo60(seed)
    with seed.session() as session, session.begin():
        batch_id = int(
            session.scalar(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"),
                {"t": tenant_id},
            )
        )
        customer_id = int(
            session.scalar(
                text(
                    "SELECT customer_id FROM std_customers"
                    " WHERE tenant_id = :t AND external_code = 'STORE-A'"
                ),
                {"t": tenant_id},
            )
        )
        session.execute(
            text(
                """
                INSERT INTO std_returns
                  (tenant_id, doc_no, business_date, posted_at, customer_id,
                   batch_id, return_status, header_return_amount_cents)
                VALUES (:t, 'RET-HEADER-ONLY', '2026-12-14', now(), :cid, :bid,
                        'confirmed', 700)
                """
            ),
            {"t": tenant_id, "cid": customer_id, "bid": batch_id},
        )
    tools = _toolset(tenant_id, "boss", tmp_path)
    returns = tools.get_returns_analysis(**_PERIOD, keyword="王老吉")["data"]
    assert returns["summary"]["return_coverage_status"] == "unallocated_header_returns"
    assert returns["summary"]["returns_cents"] is None
    assert returns["summary"]["net_sales_cents"] is None
    assert returns["summary"]["return_doc_count"] == 2
    assert {row["doc_ref"] for row in returns["sample_return_doc_refs"]} == {
        "return:RET-CONFIRMED",
        "return:RET-HEADER-ONLY",
    }

    profit = tools.get_profit_and_loss_ranking(**_PERIOD, keyword="王老吉")["data"]
    assert profit["summary"]["net_sales_cents"] is None
    assert profit["summary"]["gross_profit_one_cents"] is None
    assert profit["summary"]["cost_coverage_status"] == "unverified_returns"

    compared = tools.compare_periods_or_entities(
        mode="brand_keyword", left="王老吉", right="好来", **_PERIOD
    )["data"]
    assert compared["left_metrics"]["return_coverage_status"] == "unallocated_header_returns"
    assert compared["left_metrics"]["net_sales_cents"] is None
    assert compared["deltas"]["net_sales_diff_cents"] is None


def test_region_uses_event_route_and_reversed_original_is_not_inversion(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_wo60(seed)
    with seed.session() as session, session.begin():
        ids = (
            session.execute(
                text(
                    """
                    SELECT o.order_id, l.line_id, o.billing_customer_id, o.batch_id
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN std_products p ON p.product_id = l.product_id
                    WHERE o.tenant_id = :t AND o.doc_no = 'SO-A-DEC' AND p.sku = 'WLJ-01'
                    """
                ),
                {"t": tenant_id},
            )
            .mappings()
            .one()
        )
        customer_id = int(ids["billing_customer_id"])
        batch_id = int(ids["batch_id"])
        cross_route = _insert_order(
            session,
            tenant_id,
            batch_id,
            customer_id,
            "SO-A-WEST",
            "2026-12-11",
            "西线",
        )
        product_id = int(
            session.scalar(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t AND sku = 'WLJ-01'"),
                {"t": tenant_id},
            )
        )
        _insert_sales_line(session, tenant_id, cross_route, product_id, 1, 1000, 300)
        reversal_id = _insert_order(
            session,
            tenant_id,
            batch_id,
            customer_id,
            "SO-A-DEC-REVERSAL",
            "2026-12-15",
            "昆明",
        )
        session.execute(
            text(
                "UPDATE std_sales_orders SET is_reversal = TRUE, original_doc_id = :original"
                " WHERE tenant_id = :t AND order_id = :reversal"
            ),
            {"t": tenant_id, "original": int(ids["order_id"]), "reversal": reversal_id},
        )
        _insert_sales_line(session, tenant_id, reversal_id, product_id, 10, 250, 300)
    tools = _toolset(tenant_id, "boss", tmp_path)
    compared = tools.compare_periods_or_entities(
        mode="region", left="昆明", right="西线", **_PERIOD
    )["data"]
    assert compared["left_metrics"]["order_count"] == 1
    assert compared["right_metrics"]["order_count"] == 2
    assert compared["left_metrics"]["active_stores"] == 1
    assert compared["right_metrics"]["active_stores"] == 2
    profit = tools.get_profit_and_loss_ranking(**_PERIOD, keyword="王老吉")["data"]
    assert profit["inversion_items"] == []


def test_ilike_wildcards_are_literal_and_dim_node_filters_every_return_profit_scope(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_wo60(seed)
    tools = _toolset(tenant_id, "boss", tmp_path)

    for query in ("_", "%", "\\"):
        result = tools.search_entities(query=query)["data"]
        for key in ("brands", "products", "categories", "customers", "regions"):
            assert result[key] == [], (query, key, result[key])

    returns = tools.get_returns_analysis(**_PERIOD, dim_node="昆明")["data"]
    assert returns["scope"]["dim_node"] == "昆明"
    assert returns["scope"]["route_filter_applied"] is True
    assert returns["scope"]["matched"] is True
    assert returns["summary"]["gross_sales_cents"] == 3500
    assert returns["summary"]["returns_cents"] == 600
    assert returns["summary"]["net_sales_cents"] == 2900
    assert {row["customer_name"] for row in returns["top_return_customers"]} == {"昆明测试超市"}

    profit = tools.get_profit_and_loss_ranking(**_PERIOD, dim_node="昆明")["data"]
    assert profit["scope"]["dim_node"] == "昆明"
    assert profit["scope"]["matched"] is True
    assert profit["summary"]["net_sales_cents"] == 2900
    assert {row["doc_no"] for row in profit["inversion_items"]} == {"SO-A-DEC"}
    assert {row["sku"] for row in profit["items"]} == {"WLJ-01", "HL-01", "DISCOUNT"}

    missing_returns = tools.get_returns_analysis(**_PERIOD, dim_node="不存在线路")["data"]
    assert missing_returns["scope"]["matched"] is False
    assert missing_returns["summary"]["gross_sales_cents"] is None
    assert missing_returns["summary"]["returns_cents"] is None
    assert missing_returns["summary"]["net_sales_cents"] is None
    assert "未命中该线路订单或当前岗位无权查看" in missing_returns["disclosure"]

    missing_profit = tools.get_profit_and_loss_ranking(**_PERIOD, dim_node="不存在线路")["data"]
    assert missing_profit["scope"]["matched"] is False
    assert missing_profit["summary"]["net_sales_cents"] is None
    assert missing_profit["summary"]["gross_profit_one_cents"] is None
    assert missing_profit["summary"]["gross_margin_one_pct"] is None
    assert "未命中该线路订单或当前岗位无权查看" in missing_profit["disclosure"]


def test_literal_percent_underscore_keywords_hit_all_tools(seed: Any, tmp_path: Path) -> None:
    tenant_id = _seed_wo60(seed)
    with seed.session() as session:
        escaped = session.execute(
            text("SELECT '德佑75%酒精湿巾' ILIKE :kw ESCAPE '\\'"),
            {"kw": "%75\\%酒精%"},
        ).scalar_one()
        assert escaped is True

    with seed.session() as session, session.begin():
        batch_id = int(
            session.scalar(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"),
                {"t": tenant_id},
            )
        )
        customer_id = int(
            session.scalar(
                text(
                    "SELECT customer_id FROM std_customers"
                    " WHERE tenant_id = :t AND external_code = 'STORE-A'"
                ),
                {"t": tenant_id},
            )
        )
        product_ids: dict[str, int] = {}
        for sku, name in (
            ("PCT-75", "测试75%酒精湿巾"),
            ("UNDER-AB", "测试A_B产品"),
        ):
            product_ids[sku] = int(
                session.execute(
                    text(
                        "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                        " VALUES (:t, :sku, :name, '测试') RETURNING product_id"
                    ),
                    {"t": tenant_id, "sku": sku, "name": name},
                ).scalar_one()
            )
        order_id = _insert_order(
            session,
            tenant_id,
            batch_id,
            customer_id,
            "SO-LITERAL-WILDCARDS",
            "2026-12-10",
            "昆明",
        )
        percent_line_id = _insert_sales_line(
            session, tenant_id, order_id, product_ids["PCT-75"], 2, 500, 300
        )
        _insert_sales_line(session, tenant_id, order_id, product_ids["UNDER-AB"], 1, 300, 200)
        return_id = int(
            session.execute(
                text(
                    """
                    INSERT INTO std_returns
                      (tenant_id, doc_no, business_date, posted_at, customer_id,
                       batch_id, return_status)
                    VALUES (:t, 'RET-LITERAL-PERCENT', '2026-12-12', now(), :cid, :bid,
                            'confirmed')
                    RETURNING return_id
                    """
                ),
                {"t": tenant_id, "cid": customer_id, "bid": batch_id},
            ).scalar_one()
        )
        session.execute(
            text(
                """
                INSERT INTO std_return_lines
                  (tenant_id, return_id, product_id, trade_unit, trade_qty,
                   trade_unit_price_cents, base_unit, base_qty, source_line_id)
                VALUES (:t, :rid, :pid, '罐', 1, 500, '罐', 1, :source)
                """
            ),
            {
                "t": tenant_id,
                "rid": return_id,
                "pid": product_ids["PCT-75"],
                "source": percent_line_id,
            },
        )

    tools = _toolset(tenant_id, "boss", tmp_path)
    percent_products = tools.search_entities(query="75%酒精")["data"]["products"]
    assert [row["sku"] for row in percent_products] == ["PCT-75"]
    underscore_products = tools.search_entities(query="A_B")["data"]["products"]
    assert [row["sku"] for row in underscore_products] == ["UNDER-AB"]

    returns = tools.get_returns_analysis(**_PERIOD, keyword="75%酒精")["data"]
    assert returns["summary"]["gross_sales_cents"] == 1000
    assert returns["summary"]["returns_cents"] == 500
    assert returns["summary"]["net_sales_cents"] == 500
    assert {row["sku"] for row in returns["top_return_products"]} == {"PCT-75"}

    profit = tools.get_profit_and_loss_ranking(**_PERIOD, keyword="75%酒精")["data"]
    assert profit["summary"]["net_sales_cents"] == 500
    assert {row["sku"] for row in profit["items"]} == {"PCT-75"}

    compared = tools.compare_periods_or_entities(
        mode="brand_keyword", left="75%酒精", right="A_B", **_PERIOD
    )["data"]
    assert compared["left_metrics"]["net_sales_cents"] == 500
    assert compared["right_metrics"]["net_sales_cents"] == 300
    assert compared["left_metrics"]["active_skus"] == 1
    assert compared["right_metrics"]["active_skus"] == 1


def test_region_discloses_unattributed_pure_return_and_empty_store_is_not_zero_sales(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_wo60(seed)
    with seed.session() as session, session.begin():
        batch_id = int(
            session.scalar(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"),
                {"t": tenant_id},
            )
        )
        customer_id = int(
            session.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'STORE-C', '无历史订单门店', 'terminal') RETURNING customer_id"
                ),
                {"t": tenant_id},
            ).scalar_one()
        )
        product_id = int(
            session.scalar(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t AND sku = 'WLJ-01'"),
                {"t": tenant_id},
            )
        )
        return_id = int(
            session.execute(
                text(
                    """
                    INSERT INTO std_returns
                      (tenant_id, doc_no, business_date, posted_at, customer_id,
                       batch_id, return_status)
                    VALUES (:t, 'RET-NO-ORDER', '2026-12-13', now(), :cid, :bid, 'confirmed')
                    RETURNING return_id
                    """
                ),
                {"t": tenant_id, "cid": customer_id, "bid": batch_id},
            ).scalar_one()
        )
        session.execute(
            text(
                """
                INSERT INTO std_return_lines
                  (tenant_id, return_id, product_id, trade_unit, trade_qty,
                   trade_unit_price_cents, base_unit, base_qty)
                VALUES (:t, :rid, :pid, '罐', 2, 450, '罐', 2)
                """
            ),
            {"t": tenant_id, "rid": return_id, "pid": product_id},
        )
    tools = _toolset(tenant_id, "boss", tmp_path)
    compared = tools.compare_periods_or_entities(
        mode="region", left="昆明", right="西线", **_PERIOD
    )["data"]
    assert compared["unattributed_returns_cents"] == 900
    assert compared["unattributed_return_lines"] == 1
    assert compared["attribution_status"] == "partial_route_attribution"
    assert compared["left_metrics"]["return_coverage_status"] == "partial_route_attribution"
    assert any("9.00 元（1 行）无法归属" in note for note in compared["notes"])

    scoped = tools.get_returns_analysis(**_PERIOD, dim_node="昆明")["data"]
    assert scoped["scope"]["unattributed_returns_cents"] == 900
    assert scoped["scope"]["unattributed_return_lines"] == 1

    right_store_key = tools.search_entities(query="桥西超市")["data"]["customers"][0]["store_key"]
    stores = tools.compare_periods_or_entities(
        mode="store", left="NO-SUCH-STORE", right=right_store_key, **_PERIOD
    )["data"]
    assert stores["matched"] is False
    assert stores["left_metrics"]["matched"] is False
    assert stores["left_metrics"]["gross_sales_cents"] is None
    assert stores["left_metrics"]["net_sales_cents"] is None
    assert stores["right_metrics"]["matched"] is True
    assert stores["deltas"]["order_count_diff"] is None


def test_team_rank_is_pending_when_return_coverage_is_incomplete(seed: Any, tmp_path: Path) -> None:
    tenant_id = _seed_wo60(seed)
    with seed.session() as session, session.begin():
        session.execute(
            text(
                "DELETE FROM sync_batch_coverage WHERE tenant_id = :t"
                " AND domain = 'returns' AND business_date >= '2026-12-01'"
                " AND business_date < '2026-12-19'"
            ),
            {"t": tenant_id},
        )
    result = _toolset(tenant_id, "boss", tmp_path).get_sales_rep_performance(**_PERIOD)["data"]
    assert result["ranking_status"] == "待核"
    assert result["ranking_metric"] is None
    assert result["team_ranking_visible"] is False
    assert result["rep_items"]
    assert all(row["rank"] is None for row in result["rep_items"])


def test_reversal_gift_and_header_only_fixtures_keep_audit_and_inversion_boundaries(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_wo60(seed)
    with seed.session() as session, session.begin():
        ids = (
            session.execute(
                text(
                    """
                    SELECT o.order_id, o.billing_customer_id, o.batch_id, p.product_id
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN std_products p ON p.product_id = l.product_id
                    WHERE o.tenant_id = :t AND o.doc_no = 'SO-B-DEC' LIMIT 1
                    """
                ),
                {"t": tenant_id},
            )
            .mappings()
            .one()
        )
        session.execute(
            text(
                """
                INSERT INTO std_sales_order_lines
                  (tenant_id, order_id, product_id, trade_unit, trade_qty,
                   trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)
                VALUES (:t, :oid, :pid, '罐', 1, 0, '罐', 1, 1000, TRUE)
                """
            ),
            {
                "t": tenant_id,
                "oid": int(ids["order_id"]),
                "pid": int(ids["product_id"]),
            },
        )
        header_id = _insert_order(
            session,
            tenant_id,
            int(ids["batch_id"]),
            int(ids["billing_customer_id"]),
            "SO-HEADER-ONLY",
            "2026-12-12",
            "西线",
            status="header_only",
        )
        _insert_sales_line(session, tenant_id, header_id, int(ids["product_id"]), 1, 100, 900)
        original_return_id = int(
            session.scalar(
                text(
                    "SELECT return_id FROM std_returns WHERE tenant_id = :t"
                    " AND doc_no = 'RET-CONFIRMED'"
                ),
                {"t": tenant_id},
            )
        )
        session.execute(
            text(
                """
                INSERT INTO std_returns
                  (tenant_id, doc_no, business_date, posted_at, customer_id,
                   batch_id, return_status, is_reversal, original_doc_id)
                VALUES (:t, 'RET-REVERSAL', '2026-12-15', now(), :cid, :bid,
                        'confirmed', TRUE, :original)
                """
            ),
            {
                "t": tenant_id,
                "cid": int(ids["billing_customer_id"]),
                "bid": int(ids["batch_id"]),
                "original": original_return_id,
            },
        )
    tools = _toolset(tenant_id, "boss", tmp_path)
    audit = tools.get_data_completeness_audit(**_PERIOD)["data"]
    assert audit["sync_span"]["confirmed_returns"] == 1

    profit = tools.get_profit_and_loss_ranking(**_PERIOD, sort_by="inversion_alerts")["data"]
    inversion_docs = {row["doc_no"] for row in profit["inversion_items"]}
    assert "SO-HEADER-ONLY" not in inversion_docs
    assert "SO-B-DEC" not in inversion_docs  # 赠品零售价不得伪造倒挂
    assert any(row["sku"] == "WLJ-01" for row in profit["items"])
